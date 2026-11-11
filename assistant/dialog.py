"""Диалог чата: состояние, политика вопросов, подбор и ранжирование, ответы. Раздел 11 ТЗ."""
import math
import re
from collections import Counter
from itertools import combinations

from django.conf import settings
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from realty import geo
from realty.models import Property
from realty.normalize import _tables as _dictionaries
from realty.selectors import base_qs, seller_text
from realty.templatetags.geodom import num, usd
from realty.validator import usd_rate
from warehouse.marts import date_key, latest_date
from warehouse.models import FactChatEvent, FactDistrictPriceDaily, FactForecast

from . import nlu
from .models import ChatMessage, ChatSession

# Веса четырёх частей ранжирования (раздел 11): вручную, пока нет кликов для обучения.
WEIGHTS = {"soft": 0.40, "price": 0.30, "address": 0.10, "fresh": 0.20}
SHOW = 5
MANY = 30  # больше этого числа вариантов: вопрос по признаку, который лучше делит выдачу
ASK_SOFT_FROM = 6  # ниже этого числа вариантов уточнять незачем
LANDMARK_KM = 1.5
STATE_TTL = 3600
MODEL_NOTE = "Оценка модели, не гарантия цены."
INTRO = ("Я программа подбора жилья в Бишкеке по объявлениям с карты, не человек и не риелтор. Напишите, что ищете: сделку, "
         "бюджет, комнаты, район, этаж, ремонт, материал. Например: «Куплю двушку в центре до 100 тысяч, не на первом этаже». "
         "Ещё могу назвать цены района, прогноз и сравнить показанные варианты с оценкой модели.")
REASONS = [("floor_low", "низкий этаж"), ("floor_high", "высокий этаж"), ("price_high", "дорого"), ("area_small", "маленькая площадь"),
           ("area_big", "слишком большая площадь"), ("condition_bad", "ремонт"), ("location_bad", "район"),
           ("material_bad", "материал дома"), ("other", "другая причина")]
CONDITION_RANK = ["euro", "good", "average", "pso", "unfinished"]
CONDITION_LABEL = dict(Property.CONDITIONS)
MATERIAL_LABEL = dict(Property.MATERIALS)
QUALITY = {"beats_naive": "на проверке лучше наивного прогноза", "naive_only": "модель не обошла наивный прогноз, показан он",
           "preliminary": "предварительный, истории мало", "by_district": "сота считается через прогноз района"}
FIELDS = ("id", "address", "title", "district", "district_approx", "rooms", "area", "floor", "floors_total", "price_usd", "price_per_m2",
          "condition", "material", "est_ppm2", "est_low", "est_high", "est_diff_pct", "geo_precision", "lat", "lng", "published_at",
          "first_seen_at", "deal_type", "property_type")
FLOOR_KEYS = ("floor_min", "floor_max", "not_first", "not_last")
_FEATURES = {"district": "район", "condition": "ремонт", "floor": "этаж", "rooms": "комнаты", "material": "материал"}


def new_state():
    return {"cond": {}, "rejected": [], "liked": [], "shown": [], "last": [], "asked": [], "expect": None, "offer": None,
            "page": 0, "budget_any": False, "prefs": {}}


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def options_word(n):
    return f"{num(n)} {plural(n, 'вариант', 'варианта', 'вариантов')}"


def _rate():
    return usd_rate(timezone.localdate())


def to_usd(value, currency, deal):
    """Бюджет в долларах. Сумма без валюты читается по сделке: «80» при покупке — 80 тысяч, «30000» в аренде — сомы."""
    if value is None:
        return None
    if currency == "kgs":
        return value / _rate()
    if currency == "usd":
        return value
    if deal == "rent":
        if value < 100:
            return value * 1000 / _rate()
        return value / _rate() if value >= 10000 else value
    return value * 1000 if value < 1000 else value


# --- подбор

def _filters(cond, skip=()):
    deal, currency = cond.get("deal") or "sale", cond.get("currency")
    f = {"clean": 1, "deal": deal}
    if cond.get("ptype") and "ptype" not in skip:
        f["ptype"] = cond["ptype"]
    if cond.get("rooms") and "rooms" not in skip:
        f["rooms"] = list(cond["rooms"])
    if "budget" not in skip:
        if cond.get("price_max") is not None:
            f["price_max"] = to_usd(cond["price_max"], currency, deal)
        if cond.get("price_min") is not None:
            f["price_min"] = to_usd(cond["price_min"], currency, deal)
    if cond.get("district") and "place" not in skip:
        f["district"] = list(cond["district"])
    if "floor" not in skip:
        for key in FLOOR_KEYS:
            if cond.get(key) not in (None, False):
                f[key] = cond[key]
    return f


def hard_qs(state, skip=(), price_max=None):
    """Жёсткие условия и отказы. Чистые объявления: без выбросов, дубликатов и сомнительных адресов."""
    cond = state["cond"]
    f = _filters(cond, skip)
    if price_max is not None:
        f["price_max"] = price_max
    qs = base_qs(f).exclude(pk__in=state["rejected"])
    if cond.get("ptype") != "commercial" or "ptype" in skip:
        qs = qs.exclude(property_type="commercial")  # у коммерции нет комнат; показываем, только если её попросили
    if cond.get("landmark") and "place" not in skip:
        mark = _dictionaries().landmarks.get(cond["landmark"], {})
        if mark.get("lat"):
            dlat, dlng = LANDMARK_KM / 111, LANDMARK_KM / (111 * math.cos(math.radians(mark["lat"])))
            qs = qs.filter(lat__range=(mark["lat"] - dlat, mark["lat"] + dlat), lng__range=(mark["lng"] - dlng, mark["lng"] + dlng))
        elif mark.get("district"):
            qs = qs.filter(district=mark["district"])
    for key, field, group in (("district_no", "district", "place_no"), ("material_no", "material", "material_no")):
        if cond.get(key) and group not in skip:
            qs = qs.exclude(**{f"{field}__in": cond[key]})
    if cond.get("condition_only") and "condition_only" not in skip:
        qs = qs.filter(condition__in=cond["condition_only"])
    if "area_limits" not in skip:
        if cond.get("area_floor"):
            qs = qs.filter(area__gte=cond["area_floor"])
        if cond.get("area_ceil"):
            qs = qs.filter(area__lte=cond["area_ceil"])
    return qs


def _soft_qs(qs, cond):
    if cond.get("condition"):
        qs = qs.filter(condition__in=cond["condition"])
    if cond.get("material"):
        qs = qs.filter(material__in=cond["material"])
    if cond.get("area_min"):
        qs = qs.filter(area__gte=cond["area_min"])
    if cond.get("area_max"):
        qs = qs.filter(area__lte=cond["area_max"])
    return qs


def _wishes(row, cond):
    """Выполненные и всего мягких пожеланий по объявлению."""
    checks = []
    if cond.get("condition"):
        checks.append(row["condition"] in cond["condition"])
    if cond.get("material"):
        checks.append(row["material"] in cond["material"])
    if cond.get("area_min") or cond.get("area_max"):
        checks.append((cond.get("area_min") or 0) <= row["area"] <= (cond.get("area_max") or 10 ** 6))
    return sum(checks), len(checks)


def _score(row, state, now):
    met, total = _wishes(row, state["cond"])
    soft = met / total if total else 0.0
    prefs = state.get("prefs") or {}
    liked = sum(prefs.get(k, {}).get(str(row[k]), 0) for k in ("district", "condition", "material"))
    soft = min(1.0, soft + 0.15 * liked)
    diff = row["est_diff_pct"]
    price = 0.4 if diff is None else min(1.0, max(0.0, (25 - diff) / 50))  # без оценки чуть ниже нейтрали
    address = {"exact": 1.0, "street": 0.5}.get(row["geo_precision"], 0.0)
    seen = row["published_at"] or row["first_seen_at"]
    fresh = max(0.0, 1 - (now - seen).days / 60) if seen else 0.0
    return WEIGHTS["soft"] * soft + WEIGHTS["price"] * price + WEIGHTS["address"] * address + WEIGHTS["fresh"] * fresh


def rank(qs, state):
    now = timezone.now()
    return sorted(qs.values(*FIELDS), key=lambda r: (-_score(r, state, now), r["id"]))


def _why(row, state):
    """Почему подходит: только факты объявления и условия пользователя."""
    cond, out = state["cond"], []
    limit = to_usd(cond.get("price_max"), cond.get("currency"), cond.get("deal"))
    if limit:
        out.append(f"цена {usd(row['price_usd'])} при бюджете до {usd(limit)}")
    if cond.get("rooms") and row["rooms"]:
        out.append(f"{row['rooms']} {plural(row['rooms'], 'комната', 'комнаты', 'комнат')}, как просили")
    if cond.get("landmark"):
        mark = _dictionaries().landmarks.get(cond["landmark"], {})
        if mark.get("lat") and row["lat"]:
            out.append(f"примерно {num(geo.distance_m(row['lat'], row['lng'], mark['lat'], mark['lng']) / 1000, 1)} км от ориентира «{cond['landmark']}»")
    elif cond.get("district") and row["district"]:
        out.append(f"район {row['district']}" + (" (определён приближённо)" if row["district_approx"] else ""))
    if any(cond.get(k) for k in FLOOR_KEYS) and row["floor"]:
        out.append(f"этаж {row['floor']}" + (f" из {row['floors_total']}" if row["floors_total"] else ""))
    if cond.get("condition"):
        label = CONDITION_LABEL.get(row["condition"], "").lower()
        out.append(f"ремонт: {label}" + (", как просили" if row["condition"] in cond["condition"] else ", не то, что просили"))
    if cond.get("material"):
        label = MATERIAL_LABEL.get(row["material"], "").lower()
        out.append(f"материал: {label}" + (", как просили" if row["material"] in cond["material"] else ", не то, что просили"))
    if cond.get("area_min") or cond.get("area_max"):
        out.append(f"площадь {num(row['area'])} м²")
    if row["est_diff_pct"] is not None and row["est_diff_pct"] < 0:
        out.append(f"на {num(-row['est_diff_pct'])}% дешевле оценки модели")
    if row["geo_precision"] == "exact":
        out.append("точный адрес дома")
    seen = row["published_at"]
    if seen:
        days = (timezone.now() - seen).days
        if days <= 14:
            out.append("опубликовано сегодня" if days <= 0 else f"опубликовано {days} {plural(days, 'день', 'дня', 'дней')} назад")
    return out


def cards(state, ids):
    """Карточки вариантов в порядке ids. Снятые с продажи и отвергнутые пропускаются."""
    rows = {r["id"]: r for r in Property.objects.filter(pk__in=ids, is_active=True).values(*FIELDS)}
    out = []
    for number, pk in enumerate(ids, 1):
        row = rows.get(pk)
        if not row or pk in state["rejected"]:
            continue
        diff = row["est_diff_pct"]
        est = "оценки модели нет" if diff is None else (
            f"на {num(abs(diff))}% {'дешевле' if diff < 0 else 'дороже'} оценки модели" if round(diff) else "как оценка модели")
        out.append({"id": pk, "number": number, "title": row["address"] or row["title"] or "адрес не указан", "district": row["district"],
                    "district_approx": row["district_approx"], "rooms": row["rooms"], "area": row["area"], "floor": row["floor"],
                    "floors_total": row["floors_total"], "price_usd": row["price_usd"], "price_per_m2": row["price_per_m2"],
                    "deal_type": row["deal_type"], "est_diff_pct": diff, "est_label": est, "lat": row["lat"], "lng": row["lng"],
                    "liked": pk in state["liked"], "why": _why(row, state), "url": reverse("listing", args=[pk])})
    return out


# --- условия

def _budget_label(cond):
    deal, currency = cond.get("deal"), cond.get("currency")
    low, high = cond.get("price_min"), cond.get("price_max")

    def show(value):
        if not deal and not currency:
            return num(value)
        amount = usd(to_usd(value, currency, deal))
        return f"{num(value)} сом (примерно {amount})" if currency == "kgs" else amount
    if low is not None and high is not None:
        return f"от {show(low)} до {show(high)}"
    return f"до {show(high)}" if high is not None else f"от {show(low)}"


def conditions(state):
    """Текущие условия для панели и API: группа, которую можно снять, и подпись."""
    cond, out = state["cond"], []
    if cond.get("deal"):
        out.append(("deal", "покупка" if cond["deal"] == "sale" else "аренда"))
    if cond.get("ptype"):
        out.append(("ptype", dict(Property.TYPES)[cond["ptype"]].lower()))
    if cond.get("price_max") is not None or cond.get("price_min") is not None:
        out.append(("budget", _budget_label(cond)))
    elif state.get("budget_any"):
        out.append(("budget", "бюджет не важен"))
    if cond.get("rooms"):
        out.append(("rooms", "комнат: " + ", ".join(cond["rooms"])))
    if cond.get("district"):
        out.append(("place", "район: " + ", ".join(cond["district"])))
    if cond.get("landmark"):
        out.append(("place", f"рядом с ориентиром «{cond['landmark']}», примерно до {num(LANDMARK_KM, 1)} км"))
    if cond.get("district_no"):
        out.append(("place_no", "кроме районов: " + ", ".join(cond["district_no"])))
    floors = []
    if cond.get("not_first"):
        floors.append("не первый")
    if cond.get("not_last"):
        floors.append("не последний")
    if cond.get("floor_min") and cond.get("floor_min") == cond.get("floor_max"):
        floors.append(f"только {cond['floor_min']}")
    else:
        if cond.get("floor_min"):
            floors.append(f"от {cond['floor_min']}")
        if cond.get("floor_max"):
            floors.append(f"до {cond['floor_max']}")
    if floors:
        out.append(("floor", "этаж: " + ", ".join(floors)))
    if cond.get("condition"):
        out.append(("condition", "пожелание по ремонту: " + ", ".join(CONDITION_LABEL[c].lower() for c in cond["condition"])))
    if cond.get("condition_only"):
        out.append(("condition_only", "ремонт только: " + ", ".join(CONDITION_LABEL[c].lower() for c in cond["condition_only"])))
    if cond.get("material"):
        out.append(("material", "пожелание по материалу: " + ", ".join(MATERIAL_LABEL[m].lower() for m in cond["material"])))
    if cond.get("material_no"):
        out.append(("material_no", "кроме материалов: " + ", ".join(MATERIAL_LABEL[m].lower() for m in cond["material_no"])))
    if cond.get("area_min") or cond.get("area_max"):
        out.append(("area", "пожелание по площади: " + _range_label(cond.get("area_min"), cond.get("area_max"))))
    if cond.get("area_floor") or cond.get("area_ceil"):
        out.append(("area_limits", "площадь: " + _range_label(cond.get("area_floor"), cond.get("area_ceil"))))
    return [{"key": k, "label": v} for k, v in out]


def _range_label(low, high):
    parts = ([f"от {num(low)}"] if low else []) + ([f"до {num(high)}"] if high else [])
    return " ".join(parts) + " м²"


GROUP_KEYS = {"deal": ("deal",), "ptype": ("ptype",), "budget": ("price_min", "price_max", "currency"), "rooms": ("rooms",),
              "place": ("district", "landmark"), "place_no": ("district_no",), "floor": FLOOR_KEYS, "condition": ("condition",),
              "condition_only": ("condition_only",), "material": ("material",), "material_no": ("material_no",),
              "area": ("area_min", "area_max"), "area_limits": ("area_floor", "area_ceil")}
_ANY_GROUP = {"district": "place", "budget": "budget", "floor": "floor", "condition": "condition", "material": "material",
              "rooms": "rooms", "area": "area"}


def _forget(state, group):
    for key in GROUP_KEYS.get(group, ()):
        state["cond"].pop(key, None)
    if group == "budget":  # пользователь сам снял бюджет: второй раз о нём не спрашиваем
        state["budget_any"] = True
    if group == "deal":  # суммы покупки и аренды не сравнимы
        _forget(state, "budget")
        state["budget_any"] = False


def _merge(state, parsed):
    cond, slots = state["cond"], parsed.slots
    for name in parsed.drop:
        _forget(state, _ANY_GROUP[name])
    if slots.get("deal") and cond.get("deal") and slots["deal"] != cond["deal"]:
        if "price_max" not in slots and "price_min" not in slots:
            _forget(state, "budget")
            state["budget_any"] = False  # бюджет покупки не годится для аренды: спросим новый
    if "district" in slots:
        cond.pop("landmark", None)
    if "landmark" in slots:
        cond.pop("district", None)
    if ("price_max" in slots or "price_min" in slots) and "currency" not in slots:
        cond.pop("currency", None)
    if "price_max" in slots and "price_min" not in slots and (cond.get("price_min") or 0) >= slots["price_max"]:
        cond.pop("price_min", None)
    for key in nlu.CORE:
        if key not in slots:
            continue
        if key == "district" and parsed.add and cond.get("district"):
            cond[key] = sorted(set(cond[key]) | set(slots[key]))
        else:
            cond[key] = slots[key]
    if "price_max" in slots or "price_min" in slots:
        state["budget_any"] = False


# --- ответы

def _floor_group(row):
    if not row["floor"]:
        return None
    if row["floor"] == 1:
        return "первый этаж"
    return "последний этаж" if row["floor"] == row["floors_total"] else "средние этажи"


def _feature_values(rows, feature):
    if feature == "floor":
        return Counter(g for g in map(_floor_group, rows) if g)
    if feature == "rooms":
        return Counter(r["rooms"] for r in rows if r["rooms"])
    values = Counter(r[feature] for r in rows if r[feature] and r[feature] != "unknown")
    return values


def _feature_set(cond, feature):
    if feature == "floor":
        return any(cond.get(k) for k in FLOOR_KEYS)
    if feature == "district":
        return bool(cond.get("district") or cond.get("landmark"))
    return bool(cond.get(feature))


def best_feature(rows, cond, asked, allowed=tuple(_FEATURES)):
    """Признак, который лучше делит выдачу: при ответе останется меньше всего вариантов (минимум суммы квадратов долей)."""
    best, best_score = None, 2.0
    for feature in allowed:
        if feature in asked or _feature_set(cond, feature):
            continue
        values = _feature_values(rows, feature)
        total = sum(values.values())
        if len(values) < 2 or total < len(rows) / 2:
            continue
        score = sum((v / total) ** 2 for v in values.values())
        if score < best_score:
            best, best_score = feature, score
    return best


def _question_text(feature, rows):
    values = _feature_values(rows, feature).most_common(3)

    def label(value):
        if feature == "condition":
            return CONDITION_LABEL[value].lower()
        if feature == "material":
            return MATERIAL_LABEL[value].lower()
        if feature == "rooms":
            return f"{value} {plural(value, 'комната', 'комнаты', 'комнат')}"
        return str(value)
    listed = ", ".join(f"{label(v)} ({num(n)})" for v, n in values)
    return {"district": f"Какой район предпочитаете? Больше всего вариантов: {listed}.",
            "condition": f"Какой ремонт нужен? Чаще всего: {listed}.",
            "floor": f"Какой этаж подходит? Сейчас: {listed}.",
            "rooms": f"Сколько комнат нужно? Чаще всего: {listed}.",
            "material": f"Какой материал дома предпочитаете? Чаще всего: {listed}."}[feature]


def _soft_label(cond):
    parts = []
    if cond.get("condition"):
        parts.append("с ремонтом не ниже хорошего" if set(cond["condition"]) == {"euro", "good"}
                     else "с ремонтом: " + ", ".join(CONDITION_LABEL[c].lower() for c in cond["condition"]))
    if cond.get("material"):
        parts.append("материал: " + ", ".join(MATERIAL_LABEL[m].lower() for m in cond["material"]))
    if cond.get("area_min") or cond.get("area_max"):
        parts.append("площадь " + _range_label(cond.get("area_min"), cond.get("area_max")))
    return ", ".join(parts)


def _estimate_sentence(rows):
    cheaper = [-r["est_diff_pct"] for r in rows if r["est_diff_pct"] is not None and r["est_diff_pct"] < 0]
    if not cheaper:
        return ""
    span = f"{num(min(cheaper))}–{num(max(cheaper))}%" if len(cheaper) > 1 and round(min(cheaper)) != round(max(cheaper)) else f"{num(max(cheaper))}%"
    who = "Он" if len(rows) == 1 else "Все" if len(cheaper) == len(rows) else f"{num(len(cheaper))} из них"
    return f"{who} дешевле оценки модели на {span}; это оценка модели, не гарантия цены."


def _relax(state):
    """Нет вариантов: какое условие сужает сильнее всего и сколько появится при его ослаблении. Числа считает настоящий запрос."""
    cond, tried = state["cond"], {}
    groups = [g for g, keys in GROUP_KEYS.items() if g in ("budget", "place", "rooms", "floor", "ptype", "place_no", "material_no", "condition_only", "area_limits")
              and any(cond.get(k) not in (None, False, [], "") for k in keys if k != "currency")]
    for group in groups:
        tried[group] = hard_qs(state, skip=(group,)).count()
    labels = {c["key"]: c["label"] for c in conditions(state)}
    if not tried or max(tried.values()) == 0:
        pairs = {pair: hard_qs(state, skip=pair).count() for pair in combinations(groups, 2)}
        if not pairs or max(pairs.values()) == 0:
            return "Смягчение одного или двух условий не помогает: таких объявлений в базе нет. Начните новый поиск или измените сделку и тип жилья.", None
        pair = max(pairs, key=pairs.get)
        return (f"Одно условие дела не меняет. Если убрать условия «{labels.get(pair[0], pair[0])}» и «{labels.get(pair[1], pair[1])}», "
                f"появится {options_word(pairs[pair])}. Убрать?"), {"groups": list(pair), "count": pairs[pair]}
    strongest = max(tried, key=tried.get)
    offer = {"groups": [strongest], "count": tried[strongest]}
    label = labels.get(strongest, strongest)
    if strongest == "budget" and cond.get("price_max") is not None:
        limit = to_usd(cond["price_max"], cond.get("currency"), cond.get("deal"))
        unit = 5000 if cond.get("deal") != "rent" else 50
        cheapest = list(hard_qs(state, skip=("budget",)).order_by("price_usd").values_list("price_usd", flat=True)[:3])
        step = math.ceil((cheapest[-1] - limit) / unit) * unit  # столько нужно, чтобы появилось до трёх самых дешёвых
        count = hard_qs(state, price_max=limit + step).count()
        if step > 0 and count:
            offer = {"groups": ["budget"], "count": count, "price_max": limit + step}
            text = f"Сильнее всего сужает бюджет. Если поднять его на {usd(step)}, появится {options_word(count)}. Поднять?"
        else:  # мешает нижняя граница, а не верхняя: поднимать незачем
            text = f"Сильнее всего сужает условие «{label}»: если его убрать, появится {options_word(tried[strongest])}. Убрать?"
    else:
        text = f"Сильнее всего сужает условие «{label}»: если его убрать, появится {options_word(tried[strongest])}. Убрать?"
    others = sorted(((n, g) for g, n in tried.items() if g != strongest and n), reverse=True)[:1]
    if others:
        n, group = others[0]
        text += f" Без условия «{labels.get(group, group)}» их было бы {num(n)}."
    return text, offer


def _search(state, lead=""):
    cond = state["cond"]
    prefix = f"{lead} " if lead else ""
    if not cond.get("deal"):
        state["expect"] = "deal"
        return {"text": f"{prefix}Вы покупаете или снимаете?", "shown_ids": []}
    if cond.get("price_max") is None and cond.get("price_min") is None and not state.get("budget_any"):
        state["expect"] = "budget"
        example = "до 80 тысяч долларов" if cond["deal"] == "sale" else "до 500 долларов в месяц"
        return {"text": f"{prefix}Какой бюджет? Например: {example}.", "shown_ids": []}
    qs = hard_qs(state)
    total = qs.count()
    if not total:
        text, offer = _relax(state)
        state["offer"], state["last"], state["page"] = offer, [], 0
        return {"text": f"{prefix}По этим условиям вариантов нет. {text}", "shown_ids": [], "offer": offer}
    rows = rank(qs, state)
    has_soft = bool(_soft_label(cond))
    soft_total = _soft_qs(qs, cond).count() if has_soft else total
    start = state["page"] * SHOW
    if start >= total:
        state["page"], start = 0, 0
        prefix += "Новых вариантов больше нет, показываю с начала. "
    picked = rows[start:start + SHOW]
    ids = [r["id"] for r in picked]
    state["last"] = ids
    state["shown"] = list(dict.fromkeys(state["shown"] + ids))
    parts = [f"Нашёл {options_word(total)}."]
    if has_soft:
        parts.append(f"Из них {_soft_label(cond)}: {num(soft_total)}." if soft_total else f"Вариантов, где {_soft_label(cond)}, нет: показываю ближайшие.")
    if total > SHOW:
        parts.append(f"Показываю {start + 1}–{start + len(picked)} по порядку соответствия." if start else f"Показываю {len(picked)} лучших.")
    sentence = _estimate_sentence(picked)
    if sentence:
        parts.append(sentence)
    effective = soft_total if has_soft and soft_total else total
    feature = None
    if not state["page"]:
        if effective > MANY:
            feature = best_feature(rows, cond, state["asked"])
        elif effective >= ASK_SOFT_FROM:
            feature = best_feature(rows, cond, state["asked"], allowed=("condition", "material"))
    if feature:
        parts.append(_question_text(feature, rows))
        state["asked"].append(feature)
        state["expect"] = feature
    return {"text": prefix + " ".join(parts), "shown_ids": ids}


def _target(state, parsed):
    last = state["last"]
    numbers = parsed.slots.get("ordinal") or []
    if numbers:
        return last[numbers[0] - 1] if 0 < numbers[0] <= len(last) else None
    return last[0] if last else None


def _row(pk):
    return Property.objects.filter(pk=pk).values(*FIELDS).first()


def _title(row):
    return row["address"] or row["title"] or f"Вариант {row['id']}"


def _place_price(place, deal, ptype="all", group="all"):
    day = latest_date()
    if not day:
        return None
    rows = FactDistrictPriceDaily.objects.filter(date_id=date_key(day), district=place, deal_type=deal)
    return rows.filter(property_type=ptype, rooms_group=group).first() or rows.filter(property_type="all", rooms_group="all").first()


def _price_line(place, deal, ptype, group):
    row = _place_price(place, deal, ptype, group)
    if not row:
        return f"{place}: данных нет."
    if row.count < 5:
        return f"{place}: мало данных, объявлений всего {num(row.count)}."
    unit = "$/м² в месяц" if deal == "rent" else "$/м²"
    return (f"{place}: медиана {num(row.median_ppm2)} {unit}, половина объявлений от {num(row.p25)} до {num(row.p75)}; "
            f"медианная цена {usd(row.median_price)}, площадь {num(row.median_area)} м²; объявлений {num(row.count)}.")


def _district_price(state, parsed, text):
    slots, cond = parsed.slots, state["cond"]
    deal = slots.get("deal") or cond.get("deal") or "sale"
    places = slots.get("district") or cond.get("district") or [settings.CITY_NAME]
    rooms = slots.get("rooms") or []
    group = rooms[0] if len(rooms) == 1 else "all"
    group = "4+" if group.rstrip("+").isdigit() and int(group.rstrip("+")) >= 4 else group
    ptype = slots.get("ptype", "all")
    what = "аренда" if deal == "rent" else "продажа"
    day = latest_date()
    if re.search(r"дешев|дорог", nlu.clean(text)) and not slots.get("district") and day:
        rows = list(FactDistrictPriceDaily.objects.filter(date_id=date_key(day), deal_type=deal, property_type="all", rooms_group="all", count__gte=5)
                    .exclude(district__in=(settings.CITY_NAME, "")).order_by("median_ppm2"))
        if rows:
            return {"text": f"По медиане цены за м², {what}: дешевле всего {rows[0].district} ({num(rows[0].median_ppm2)} $/м²), дороже всего {rows[-1].district} "
                            f"({num(rows[-1].median_ppm2)} $/м²). В сравнении районы с 5 и более объявлениями. Это цены предложения, а не сделок.", "shown_ids": []}
    lines = [_price_line(p, deal, ptype, group) for p in places]
    return {"text": f"Цены предложения, {what}. " + " ".join(lines) + " Это цены из объявлений, а не сделок.", "shown_ids": []}


def _estimate(state, parsed):
    pk = _target(state, parsed)
    if not pk:
        return {"text": "Оценка считается для показанного варианта, а пока показывать нечего. Сначала опишите, что ищете. Оценить свою квартиру можно на странице «Оценка цены».", "shown_ids": []}
    row = _row(pk)
    deal = row["deal_type"]
    asked = parsed.slots.get("price")
    price = to_usd(asked, parsed.slots.get("currency"), deal) if asked else row["price_usd"]
    head = f"{_title(row)}: цена {usd(price)}" + (" (ваша сумма)" if asked else " из объявления")
    if not row["est_ppm2"]:
        line = _price_line(row["district"] or settings.CITY_NAME, deal, "all", "all")
        return {"text": f"{head}, {num(price / row['area'])} $/м². Оценки модели по этому варианту пока нет, поэтому сравнить могу только с районом. {line}", "shown_ids": []}
    estimate, low, high = row["est_ppm2"] * row["area"], (row["est_low"] or row["est_ppm2"]) * row["area"], (row["est_high"] or row["est_ppm2"]) * row["area"]
    diff = (price / estimate - 1) * 100
    if price < low:
        verdict = "Это ниже интервала оценки: цена выгодная, но стоит проверить состояние и документы."
    elif price > high:
        verdict = "Это выше интервала оценки: есть смысл торговаться."
    else:
        verdict = "Это в пределах интервала оценки: цена близка к рынку."
    side = "ниже" if diff < 0 else "выше"
    return {"text": f"{head}, на {num(abs(diff))}% {side} оценки {usd(estimate)} (интервал 80%: {usd(low)}–{usd(high)}). {verdict} {MODEL_NOTE}", "shown_ids": []}


def _forecast(state, parsed):
    slots, cond = parsed.slots, state["cond"]
    deal = slots.get("deal") or cond.get("deal") or "sale"
    places = slots.get("district") or cond.get("district") or []
    place = places[0] if places else settings.CITY_NAME
    wanted = slots.get("horizon")
    horizons = [min((1, 3, 6), key=lambda h: abs(h - wanted))] if wanted else [1, 3, 6]

    def read(scope, key):
        return list(FactForecast.objects.filter(scope=scope, key=key, deal_type=deal, horizon__in=horizons).order_by("horizon"))
    rows = read("district", place) if place != settings.CITY_NAME else read("city", place)
    note = ""
    if not rows and place != settings.CITY_NAME:
        note = f"По району {place} отдельного прогноза нет, показываю по городу. "
        rows = read("city", settings.CITY_NAME)
        place = settings.CITY_NAME
    what = "аренда" if deal == "rent" else "продажа"
    if not rows:
        return {"text": f"Прогноза по рынку ({what}) пока нет: модель не обучена или истории цен слишком мало. Подробности на странице «Прогноз».", "shown_ids": []}
    unit = "$/м² в месяц" if deal == "rent" else "$/м²"
    lines = [f"через {r.horizon} мес. {num(r.ppm2_pred)} {unit} (интервал {num(r.ppm2_low)}–{num(r.ppm2_high)})" for r in rows]
    quality = QUALITY.get(rows[0].quality, rows[0].quality)
    return {"text": f"{note}Прогноз медианы цены за м², {place}, {what}: " + "; ".join(lines) + f". Качество: {quality}. Версия {rows[0].model_version}. {MODEL_NOTE}", "shown_ids": []}


def _compare(state, parsed):
    slots = parsed.slots
    if len(slots.get("district") or []) >= 2:
        deal = state["cond"].get("deal") or "sale"
        return {"text": "Сравнение районов, цены предложения. " + " ".join(_price_line(p, deal, "all", "all") for p in slots["district"]), "shown_ids": []}
    last = state["last"]
    numbers = [n for n in (slots.get("ordinal") or []) if 0 < n <= len(last)]
    if len(numbers) < 2:
        numbers = list(range(1, len(last) + 1))[:3]
    if len(numbers) < 2:
        return {"text": "Сравнивать пока нечего: нужно хотя бы два показанных варианта. Опишите, что ищете.", "shown_ids": []}
    rows = [(n, _row(last[n - 1])) for n in numbers]
    lines = []
    for n, row in rows:
        floor = f"этаж {row['floor']}" + (f"/{row['floors_total']}" if row["floors_total"] else "") if row["floor"] else "этаж не указан"
        diff = row["est_diff_pct"]
        est = "оценки нет" if diff is None else f"{'дешевле' if diff < 0 else 'дороже'} оценки на {num(abs(diff))}%"
        lines.append(f"{n}. {_title(row)}: {usd(row['price_usd'])}, {num(row['price_per_m2'])} $/м², {num(row['area'])} м², {floor}, {CONDITION_LABEL.get(row['condition'], '').lower()}, {est}.")
    cheapest = min(rows, key=lambda x: x[1]["price_per_m2"])[0]
    largest = max(rows, key=lambda x: x[1]["area"])[0]
    return {"text": " ".join(lines) + f" Дешевле за метр: вариант {cheapest}. Больше площадь: вариант {largest}. Оценка модели, не гарантия цены.", "shown_ids": []}


def _add_reason(state, row, reason):
    """Причина отказа становится условием. Возвращает, что добавлено, словами."""
    cond = state["cond"]
    if reason == "floor_low":
        if row["floor"]:
            cond["floor_min"] = max(row["floor"] + 1, cond.get("floor_min") or 0)
            return f"этаж от {cond['floor_min']}"
        cond["not_first"] = True
        return "не первый этаж"
    if reason == "floor_high" and row["floor"] and row["floor"] > 1:
        cond["floor_max"] = row["floor"] - 1
        return f"этаж до {cond['floor_max']}"
    if reason == "price_high":
        limit = round(row["price_usd"] * 0.95)
        current = to_usd(cond.get("price_max"), cond.get("currency"), cond.get("deal"))
        cond["price_max"], cond["currency"] = min(limit, current) if current else limit, "usd"
        return f"цена до {usd(cond['price_max'])}"
    if reason == "area_small":
        cond["area_floor"] = round(row["area"] * 1.1)
        return f"площадь от {num(cond['area_floor'])} м²"
    if reason == "area_big":
        cond["area_ceil"] = round(row["area"] * 0.9)
        return f"площадь до {num(cond['area_ceil'])} м²"
    if reason == "condition_bad":
        known = row["condition"] in CONDITION_RANK
        better = CONDITION_RANK[:CONDITION_RANK.index(row["condition"])] if known else ["euro", "good"]
        if better:
            cond["condition_only"] = better
            return "ремонт только: " + ", ".join(CONDITION_LABEL[c].lower() for c in better)
    if reason == "location_bad" and row["district"]:
        cond["district_no"] = sorted(set(cond.get("district_no", [])) | {row["district"]})
        if row["district"] in (cond.get("district") or []):
            cond["district"] = [d for d in cond["district"] if d != row["district"]]
        return f"кроме района {row['district']}"
    if reason == "material_bad" and row["material"] != "unknown":
        cond["material_no"] = sorted(set(cond.get("material_no", [])) | {row["material"]})
        return f"кроме материала «{MATERIAL_LABEL[row['material']].lower()}»"
    return ""


def apply_reaction(state, pk, reaction, reason=""):
    row = _row(pk)
    if reaction == "like":
        if pk not in state["liked"]:
            state["liked"].append(pk)
        prefs = state.setdefault("prefs", {})
        for key in ("district", "condition", "material"):
            if row[key] and row[key] != "unknown":
                prefs.setdefault(key, {})
                prefs[key][str(row[key])] = prefs[key].get(str(row[key]), 0) + 1
        return {"text": f"Отметил: {_title(row)}. Похожие варианты теперь будут выше. Ссылка на объявление есть в карточке варианта.", "shown_ids": []}
    if pk not in state["rejected"]:
        state["rejected"].append(pk)
    state["last"] = [x for x in state["last"] if x != pk]
    added = _add_reason(state, row, reason) if reason and reason != "other" else ""
    lead = f"Убрал вариант. Добавил условие: {added}." if added else "Убрал вариант и больше его не покажу. Если назовёте причину (этаж, цена, район, ремонт), учту её в поиске."
    state["page"] = 0
    return _search(state, lead)


def _reaction(state, parsed):
    pk = _target(state, parsed)
    if not pk:
        return {"text": "Сейчас нет показанного варианта с таким номером. Опишите, что ищете, и я покажу варианты.", "shown_ids": []}
    return apply_reaction(state, pk, parsed.slots.get("reaction", "dislike"), parsed.slots.get("reason", ""))


def _refine(state, parsed):
    slots = parsed.slots
    expect = state.get("expect")
    state["expect"] = None
    if slots.get("confirm"):
        offer = state.get("offer")
        state["offer"] = None
        if slots["confirm"] == "no":
            return {"text": "Хорошо, условия оставил как есть. Напишите, что изменить, или «заново», чтобы начать новый поиск.", "shown_ids": []}
        if offer:
            if offer.get("price_max"):
                state["cond"]["price_max"], state["cond"]["currency"] = offer["price_max"], "usd"
            else:
                for group in offer["groups"]:
                    _forget(state, group)
        return _search(state)
    state["offer"] = None
    if slots.get("more"):
        state["page"] += 1
        return _search(state)
    if slots.get("any") and not parsed.drop:
        if expect == "budget":
            state["budget_any"] = True
        elif expect == "deal":
            state["expect"] = "deal"
            return {"text": "Без сделки подбирать нельзя: цены покупки и аренды не сравнимы. Вы покупаете или снимаете?", "shown_ids": []}
    state["page"] = 0
    _merge(state, parsed)
    return _search(state)


def respond(state, text):
    """Один ход диалога без записи в базу: chat_eval и страница вызывают одно и то же. Состояние меняется на месте."""
    parsed = nlu.parse(text, expect=state.get("expect"))
    intent, slots = parsed.intent, parsed.slots
    understood = True
    if intent == "refine" and not slots and not parsed.drop:
        intent = "unknown"
    if intent == "unknown":
        understood = False
        reply = {"text": "Не понял. Я разбираю сделку, бюджет, комнаты, район, этаж, ремонт и материал. Например: «двушка в Джале до 80 тысяч, покупка».", "shown_ids": []}
        if state.get("expect") in ("deal", "budget"):
            reply["text"] += " Вы покупаете или снимаете?" if state["expect"] == "deal" else " Какой у вас бюджет?"
    elif intent == "reset":
        keep = state.get("rejected", [])
        state.clear()
        state.update(new_state(), rejected=keep)
        reply = {"text": "Условия сброшены. Напишите, что ищете. Варианты, от которых вы отказались, я по-прежнему не показываю.", "shown_ids": []}
    elif intent == "greeting":
        words = nlu.clean(text)
        if re.search(r"спасиб|благодар|пока|свидан", words):
            reply = {"text": "Пожалуйста. Если понадобится подбор, напишите, что ищете.", "shown_ids": []}
        else:
            reply = {"text": INTRO, "shown_ids": []}
    elif intent == "off_topic":
        reply = {"text": "Я помогаю только с подбором жилья в Бишкеке, на другие темы ответить не могу. Напишите, какое жильё ищете.", "shown_ids": []}
    elif intent == "district_price":
        reply = _district_price(state, parsed, text)
    elif intent == "estimate":
        reply = _estimate(state, parsed)
    elif intent == "forecast":
        reply = _forecast(state, parsed)
    elif intent == "compare":
        reply = _compare(state, parsed)
    elif intent == "reaction":
        reply = _reaction(state, parsed)
    elif intent == "search" and not state.get("expect") and len(slots.keys() & nlu.CORE) >= 2 and (slots.keys() & {"deal", "rooms", "ptype"}) and state["cond"]:
        keep = {k: state[k] for k in ("rejected", "liked", "prefs")}  # новая полная просьба: старые условия не смешиваем
        state.clear()
        state.update(new_state(), **keep)
        _merge(state, parsed)
        reply = _search(state)
    elif intent == "search":
        state["expect"], state["offer"], state["page"] = None, None, 0
        _merge(state, parsed)
        reply = _search(state)
    else:
        reply = _refine(state, parsed)
    reply.update(intent=intent, slots=slots, understood=understood)
    return reply


def feedback(state, pk, reaction, reason=""):
    return {**apply_reaction(state, pk, reaction, reason), "intent": "reaction", "slots": {"reaction": reaction, "reason": reason}, "understood": True}


def drop_condition(state, group):
    label = next((c["label"] for c in conditions(state) if c["key"] == group), None)
    if not label:
        return None
    _forget(state, group)
    state["page"], state["expect"], state["offer"] = 0, None, None
    return {**_search(state, f"Снял условие «{label}»."), "intent": "refine", "slots": {}, "understood": True}


# --- хранение: ChatSession с кэшем на время сессии, сообщения и события в базе

def _key(session):
    return f"chat:{session.pk}"


def load(session):
    return cache.get(_key(session)) or session.state or new_state()


def save(session, state):
    session.state = state
    session.save(update_fields=["state", "updated_at"])
    cache.set(_key(session), state, STATE_TTL)


def mask(text):
    """Телефоны и почта не хранятся ни в сообщениях, ни в событиях."""
    return re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "[почта]", seller_text(str(text)))[:500]


def open_session(user=None):
    """Новая сессия. Профиль прошлых условий подключается, только если вошедший пользователь на это согласился."""
    state, owner, consent = new_state(), None, False
    if user is not None and user.is_authenticated:
        prior = ChatSession.objects.filter(user=user, save_profile=True).order_by("-updated_at").first()
        if prior:
            owner, consent = user, True
            state["cond"], state["prefs"] = prior.state.get("cond", {}), prior.state.get("prefs", {})
    return ChatSession.objects.create(user=owner, state=state, save_profile=consent)


def set_profile(session, user, consent):
    session.user, session.save_profile = (user, True) if consent else (None, False)
    session.save(update_fields=["user", "save_profile", "updated_at"])


def delete_profile(user):
    """Удаляет все сессии и сообщения, привязанные к пользователю. События чата имён не содержат и остаются."""
    return ChatSession.objects.filter(user=user).delete()


def _log(session, reply, text="", clicked=None):
    FactChatEvent.objects.create(session_id=str(session.pk), date=timezone.localdate(), intent=reply.get("intent", ""), slots=reply.get("slots", {}),
                                 shown_ids=reply.get("shown_ids", []), clicked_id=clicked, understood=reply.get("understood", True), text=text[:300])


def _store(session, state, user_text, reply, event_text="", clicked=None):
    if user_text:
        ChatMessage.objects.create(session=session, role="user", text=user_text, intent=reply.get("intent", ""), slots=reply.get("slots", {}))
    ChatMessage.objects.create(session=session, role="bot", text=reply["text"], intent=reply.get("intent", ""), shown_ids=reply.get("shown_ids", []))
    _log(session, reply, event_text, clicked)
    save(session, state)
    return public(state, reply)


def public(state, reply):
    """Ответ для страницы и API: текст, текущие карточки, условия, id для подсветки на карте."""
    return {"reply": reply["text"], "intent": reply.get("intent", ""), "understood": reply.get("understood", True), "options": cards(state, state["last"]),
            "conditions": conditions(state), "highlight": list(state["last"])}


def say(session, text):
    """Телефон маскируется до разбора, иначе его цифры стали бы бюджетом. Обычные суммы маска не задевает (есть тест)."""
    masked = mask(text)
    state = load(session)
    return _store(session, state, masked, respond(state, masked), event_text=masked)


def react(session, pk, reaction, reason=""):
    state = load(session)
    reply = feedback(state, pk, reaction, reason)
    label = "Нравится" if reaction == "like" else "Не подходит" + (f": {dict(REASONS).get(reason)}" if reason else "")
    return _store(session, state, label, reply, clicked=pk if reaction == "like" else None)


def forget_condition(session, group):
    state = load(session)
    reply = drop_condition(state, group)
    return _store(session, state, "", reply) if reply else public(state, {"text": "", "intent": ""})


def reset(session):
    state = load(session)
    keep = state.get("rejected", [])
    state.clear()
    state.update(new_state(), rejected=keep)
    reply = {"text": "Условия сброшены. Напишите, что ищете.", "shown_ids": [], "intent": "reset", "slots": {}, "understood": True}
    return _store(session, state, "", reply)
