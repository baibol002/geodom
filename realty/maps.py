"""Данные карты: соты и точки. Цвета, подсказки и всплывающие окна считает Python, браузер только рисует (раздел 8)."""
import hashlib
import json
import math
import re
import time
from urllib.parse import urlencode

import h3
import pandas as pd
from django.core.cache import cache
from django.db.models import Count, F, Q
from django.urls import reverse
from django.utils.html import escape, format_html

from config.charts import SEQ, num, quantile_scale

from . import geo
from .models import Property
from .selectors import _number, _values, base_qs
from .templatetags.geodom import ppm2_unit

TTL = 300  # раздел 14: ответы карты живут 5 минут
MIN_COUNT, FEW_BELOW = 3, 5  # раздел 8: сота видна от 3 объявлений, меньше 5 — «мало данных»
MAX_POINTS = 5000
MAPPABLE = ("exact", "street")
BARGAIN_PCT = 8  # тот же порог, что у доли выгодных в витрине района
OPACITY, OPACITY_FEW = 0.58, 0.26
EXACT, STREET, SUSPECT = "#14181c", "#eb6834", "#9aa3ab"  # контрастно к синей шкале сот
CHEAP, NEAR, DEAR, NO_ESTIMATE = "#1baf7a", "#14181c", "#eb6834", "#d5d9dd"

MODES = [("hexes", "Участки"), ("points", "Объявления"), ("both", "Оба")]
RESOLUTIONS = [(7, "Крупные участки"), (8, "Средние участки"), (9, "Мелкие участки")]
ROOMS = ["1", "2", "3", "4+"]
NUMBERS = ("price_min", "price_max", "area_min", "area_max", "floor_min", "floor_max")
_ROOMS_RE = re.compile(r"\d{1,2}\+?")


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def listings_word(n):
    return plural(n, "объявление", "объявления", "объявлений")


def clean_filters(query):
    """Только известные параметры и допустимые значения: от них зависят ключ кэша и ссылки, мусор сюда не попадает."""
    deal = query.get("deal")
    out = {"deal": deal if deal in ("sale", "rent") else "sale"}
    for name, choices in (("ptype", Property.TYPES), ("condition", Property.CONDITIONS),
                          ("material", Property.MATERIALS)):
        allowed = dict(choices)
        values = sorted({v for v in _values(query, name) if v in allowed})
        if values:
            out[name] = values
    rooms = sorted({v for v in _values(query, "rooms") if _ROOMS_RE.fullmatch(v)})
    if rooms:
        out["rooms"] = rooms
    for name in NUMBERS:
        value = _number(query, name)
        if value is not None and math.isfinite(value) and value >= 0:
            out[name] = f"{value:.10g}"
    for name in ("not_first", "not_last"):
        if query.get(name):
            out[name] = "1"
    district = (query.get("district") or "").strip()[:80]
    if district:
        out["district"] = district
    box = _values(query, "bbox")
    if len(box) == 4 and all(is_number(v) for v in box):
        out["bbox"] = ",".join(box)
    if query.get("min_precision") in MAPPABLE:
        out["min_precision"] = query.get("min_precision")
    return out


def is_number(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def to_query(filters, **extra):
    return urlencode({**filters, **{k: v for k, v in extra.items() if v}}, doseq=True)


def describe(filters):
    """Подпись сохранённого поиска по его условиям."""
    parts = [dict(Property.DEALS)[filters["deal"]]]
    parts += [dict(Property.TYPES)[v].lower() for v in filters.get("ptype", [])]
    if filters.get("rooms"):
        parts.append(",".join(filters["rooms"]) + " комн.")
    if filters.get("price_min"):
        parts.append(f"от ${num(float(filters['price_min']))}")
    if filters.get("price_max"):
        parts.append(f"до ${num(float(filters['price_max']))}")
    if filters.get("area_min"):
        parts.append(f"от {num(float(filters['area_min']))} м²")
    if filters.get("area_max"):
        parts.append(f"до {num(float(filters['area_max']))} м²")
    if filters.get("district"):
        parts.append(filters["district"])
    return ", ".join(parts)[:120]


def choices():
    def types():
        present = set(Property.objects.filter(is_active=True).values_list("property_type", flat=True).distinct())
        return [(v, label) for v, label in Property.TYPES if v in present]
    return {"deals": Property.DEALS, "types": cache.get_or_set("map:types", types, TTL), "rooms": ROOMS,
            "conditions": Property.CONDITIONS, "materials": Property.MATERIALS}


def districts():
    def load():
        rows = Property.objects.filter(is_active=True).exclude(district="").values_list("district", flat=True)
        return sorted(set(rows.distinct()))
    return cache.get_or_set("map:districts", load, TTL)


def invalidate():
    """После ручного переноса точки карта не должна пять минут показывать старое место."""
    cache.set("map:generation", time.time(), None)


def price_color(ppm2, deal):
    """Цвет цены за м² среди активных объявлений той же сделки: та же шкала от зелёного к красному, что у сот."""
    def load():
        from .selectors import clean_qs
        return quantile_scale(list(clean_qs().filter(deal_type=deal).values_list("price_per_m2", flat=True)))[0]
    edges = cached(("price_edges", deal), load)
    if ppm2 is None or len(edges) < 2:
        return "#c9d6d1"
    return SEQ[sum(1 for c in edges[1:-1] if ppm2 > c)]


def cached(parts, load):
    raw = json.dumps([cache.get("map:generation", 0), parts], sort_keys=True, ensure_ascii=False)
    return cache.get_or_set("map:" + hashlib.sha1(raw.encode()).hexdigest(), load, TTL)


def hex_resolution(hex_id):
    """Разрешение соты или None, если это не сота 7, 8 или 9."""
    try:
        res = h3.get_resolution(hex_id) if h3.is_valid_cell(hex_id) else None
    except (TypeError, ValueError):
        return None
    return res if res in (7, 8, 9) else None


def hex_frame(filters, res, only=None):
    """Показатели сот по чистому набору: дубликаты, выбросы и сомнительные координаты в медиану не входят."""
    field = f"hex_r{res}"
    qs = base_qs({**filters, "clean": "1"}).filter(geo_precision__in=MAPPABLE).exclude(**{field: ""})
    if only:
        qs = qs.filter(**{field: only})
    df = pd.DataFrame(list(qs.values_list(field, "price_per_m2", "area")), columns=["hex_id", "ppm2", "area"])
    if df.empty:
        return pd.DataFrame(columns=["hex_id", "n", "median", "p25", "p75", "median_area", "mean_area"])
    by = df.groupby("hex_id")
    return pd.DataFrame({"n": by.size(), "median": by["ppm2"].median(), "p25": by["ppm2"].quantile(0.25),
                         "p75": by["ppm2"].quantile(0.75), "median_area": by["area"].median(),
                         "mean_area": by["area"].mean()}).reset_index()


def hex_geometry(hex_id):
    return {"type": "Polygon", "coordinates": [geo.cell_ring(hex_id)]}


def _hex_popup(row, filters, unit):
    n = row["n"]
    link = reverse("listings") + "?" + to_query(filters, hex=row["hex_id"])
    head = format_html("<b>{} {}</b>", n, listings_word(n))
    if n < FEW_BELOW:
        return format_html('{}<br><span class="few">объявлений мало, типичную цену не считаем</span>'
                           '<br><a class="pop-open" href="{}">Показать объявления</a>', head, link)
    return format_html('{}<br>Типичная цена {} {}<br>У половины объявлений от {} до {}<br>Типичная площадь {} м²'
                       '<br><a class="pop-open" href="{}">Показать {} {}</a>',
                       head, num(row["median"]), unit, num(row["p25"]), num(row["p75"]), num(row["median_area"]), link,
                       n, listings_word(n))


def _hex_tip(row, unit):
    n = row["n"]
    if n < FEW_BELOW:
        return f"мало данных: {n} {listings_word(n)}"
    return f"{num(row['median'])} {unit}, {n} {listings_word(n)}"


def _scale_legend(edges):
    """Границы квантильной шкалы подписью. Первый класс виден всегда; пустые классы при совпавших границах скрыты."""
    rows = []
    for i, color in enumerate(SEQ):
        low, high = edges[i], edges[i + 1]
        if i == 0 and low == high:
            rows.append({"color": color, "label": num(low)})
        elif high > low:
            rows.append({"color": color, "label": f"{num(low)}–{num(high)}"})
    return rows


def hex_layer(filters, res):
    frame = hex_frame(filters, res)
    shown = frame[frame["n"] >= MIN_COUNT].to_dict("records")
    edges, color = quantile_scale([row["median"] for row in shown])
    unit = ppm2_unit(filters["deal"])
    features = [{"type": "Feature", "geometry": hex_geometry(row["hex_id"]), "properties": {
        "fill": color(row["median"]), "opacity": OPACITY_FEW if row["n"] < FEW_BELOW else OPACITY,
        "tip": _hex_tip(row, unit), "popup": _hex_popup(row, filters, unit)}} for row in shown]
    shown_listings = sum(row["n"] for row in shown)
    return {"collection": {"type": "FeatureCollection", "features": features} if features else None,
            "legend": _scale_legend(edges) if edges else [], "cells": len(shown),
            "few_cells": sum(1 for row in shown if row["n"] < FEW_BELOW), "listings": int(shown_listings),
            "hidden": int(frame["n"].sum()) - int(shown_listings) if len(frame) else 0}


def _point_groups(color):
    plain = Q(geo_suspect=False, is_outlier=False)
    doubtful = ("Сомнительные координаты или цена", SUSPECT, ~plain)
    if color == "price":
        return [("Все объявления", SEQ[2], plain), doubtful]
    if color == "value":
        return [(f"Дешевле оценки на {BARGAIN_PCT}% и больше", CHEAP, plain & Q(est_diff_pct__lte=-BARGAIN_PCT)),
                (f"В пределах {BARGAIN_PCT}% от оценки", NEAR,
                 plain & Q(est_diff_pct__gt=-BARGAIN_PCT, est_diff_pct__lt=BARGAIN_PCT)),
                (f"Дороже оценки на {BARGAIN_PCT}% и больше", DEAR, plain & Q(est_diff_pct__gte=BARGAIN_PCT)),
                ("Оценки нет", NO_ESTIMATE, plain & Q(est_diff_pct__isnull=True)), doubtful]
    return [("Точный адрес дома", EXACT, plain & Q(geo_precision="exact")),
            ("Только улица", STREET, plain & Q(geo_precision="street")), doubtful]


def _point_style(color, precision, suspect, outlier, diff, ppm2=None, deal="sale"):
    """Цвет и пометка точки: сомнительное серое при любом режиме цвета."""
    if suspect:
        return SUSPECT, "; координаты под подозрением"
    if outlier:
        return SUSPECT, "; цена похожа на ошибку"
    if color == "price":
        return price_color(ppm2, deal), ""
    if color != "value":
        return (EXACT if precision == "exact" else STREET), ""
    if diff is None:
        return NO_ESTIMATE, "; оценки нет"
    note = f"; {num(abs(diff))}% {'дешевле' if diff < 0 else 'дороже'} оценки"
    return (CHEAP if diff <= -BARGAIN_PCT else DEAR if diff >= BARGAIN_PCT else NEAR), note


def short_price(price, deal):
    """Подпись на метке карты: $105k, $1,2M, аренда — $650."""
    if price is None:
        return ""
    if deal == "rent" or price < 10000:
        return f"${num(price)}"
    if price >= 1_000_000:
        return f"${price / 1_000_000:.1f}M".replace(".", ",")
    return f"${round(price / 1000)}k"


def point_layer(filters, color):
    qs = base_qs(filters).filter(geo_precision__in=MAPPABLE, lat__isnull=False, lng__isnull=False)
    groups = _point_groups(color)
    counts = qs.aggregate(total=Count("pk"), **{f"g{i}": Count("pk", filter=g[2]) for i, g in enumerate(groups)})
    total = counts["total"]
    prefix = reverse("listing", args=[0])[:-2]  # reverse на каждую из 5000 точек заметно дороже
    radius = 3 if total > 2000 else 4
    rows = (qs.order_by(F("published_at").desc(nulls_last=True), "-pk")
            .values_list("pk", "lat", "lng", "price_usd", "area", "address", "geo_precision", "geo_suspect",
                         "is_outlier", "est_diff_pct", "price_per_m2", "rooms", "district")[:MAX_POINTS])
    deal = filters.get("deal") or "sale"
    points = []
    for pk, lat, lng, price, area, address, precision, suspect, outlier, diff, ppm2, rooms, district in rows:
        fill, note = _point_style(color, precision, suspect, outlier, diff, ppm2, deal)
        tip = f"${num(price)}, {num(area)} м², {escape(address)}{note}"
        facts = f"{rooms}-комн., " if rooms else ""
        est = ""
        if diff is not None and abs(diff) >= 1:
            est = f'<p class="pop-{"good" if diff < 0 else "bad"}">на {num(abs(diff))}% {"дешевле" if diff < 0 else "дороже"} оценки модели</p>'
        popup = (f'<p class="pop-price">${num(price)}{" / мес" if deal == "rent" else ""}</p>'
                 f'<p>{facts}{num(area)} м² · {num(ppm2)} $/м²</p><p class="pop-addr">{escape(address or "адрес не указан")}'
                 f'{", " + escape(district) if district else ""}</p>{est}<a class="pop-open" href="{prefix}{pk}/">Открыть объявление</a>')
        points.append([round(lat, 5), round(lng, 5), fill, tip, f"{prefix}{pk}/", radius, short_price(price, deal), popup])
    legend = [{"label": g[0], "color": g[1], "count": counts[f"g{i}"]} for i, g in enumerate(groups)
              if counts[f"g{i}"]]
    return {"points": points or None, "legend": legend, "total": total}


def _build(filters, mode, res, color):
    has_estimates = base_qs(filters).filter(est_diff_pct__isnull=False).exists()
    color = color if has_estimates or color != "value" else "price"
    out = {"filters": filters, "mode": mode, "res": res, "color": color, "has_estimates": has_estimates,
           "unit": ppm2_unit(filters["deal"]), "hexes": None, "points": None, "hex_legend": [], "point_legend": [],
           "few_cells": 0, "few_color": SEQ[2], "notes": []}
    # Число в заголовке не зависит от режима показа: это все объявления по условиям.
    on_map = base_qs(filters).filter(geo_precision__in=MAPPABLE, lat__isnull=False).count()
    active = Property.objects.filter(is_active=True, duplicate_of__isnull=True)
    out["base"] = {"deal": filters["deal"], "sale": active.filter(deal_type="sale").count(),
                   "rent": active.filter(deal_type="rent").count(),
                   "duplicates": Property.objects.filter(is_active=True, duplicate_of__isnull=False).count()}
    if mode != "points":
        layer = hex_layer(filters, res)
        out.update(hexes=layer["collection"], hex_legend=layer["legend"], few_cells=layer["few_cells"],
                   cells=layer["cells"])
        if layer["hidden"]:
            n = layer["hidden"]
            out["notes"].append(f"Ещё {num(n)} {listings_word(n)} на участках, где их меньше трёх: такие участки не закрашены.")
        if not layer["cells"] and layer["hidden"]:
            out["notes"].append("Ни на одном участке нет трёх объявлений. Включите показ объявлений или ослабьте условия.")
    if mode != "hexes":
        layer = point_layer(filters, color)
        out.update(points=layer["points"], point_legend=layer["legend"])
        if layer["total"] > MAX_POINTS:
            out["notes"].append(f"Показаны {num(MAX_POINTS)} самых свежих точек из {num(layer['total'])}: больше карта "
                                "не рисует. Сузьте условия, чтобы увидеть остальные. Участки считаются по всем объявлениям.")
    out["on_map"], out["on_map_word"] = on_map, listings_word(on_map)
    return out


def build(query):
    """Всё для страницы карты по GET-параметрам. Положение карты (view) в ключ кэша не входит."""
    filters = clean_filters(query)
    mode = query.get("mode") if query.get("mode") in dict(MODES) else "hexes"
    res = int(query.get("res")) if query.get("res") in ("7", "8", "9") else 8
    color = query.get("color") if query.get("color") in ("value", "precision") else "price"
    return cached(("page", filters, mode, res, color), lambda: _build(filters, mode, res, color))
