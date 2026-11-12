"""Страница объявления: цена против рынка, ипотека, сравнение до 5 объявлений.

Два независимых мнения о цене: оценка модели (est_*) и медиана похожих объявлений рядом.
Если они согласны, вывод надёжнее; если расходятся, честно говорим об этом.
"""
from statistics import median

from django.core.cache import cache
from django.utils import timezone

from . import geo
from .selectors import clean_qs

MIN_SIMILAR = 8  # меньше похожих в соседних сотах — берём кольцо пошире
COMPARE_MAX = 5
COMPARE_KEY = "compare"
# Средней ставки по ипотеке в открытых данных НБКР за 2026 год не нашли: ставка — поле калькулятора,
# по умолчанию примерное значение коммерческих банков, человек ставит ставку своего банка.
MORTGAGE_RATE = 15.0
MORTGAGE_DOWN = 30
MORTGAGE_YEARS = 15


def similar_prices(p):
    """Цены за м² похожих объявлений: та же сделка, тип и число комнат, соседние соты, площадь ±25%.
    Вернуть (цены, радиус в кольцах сот)."""
    if not p.hex_r8 or not p.area:
        return [], 0
    base = clean_qs().filter(deal_type=p.deal_type, property_type=p.property_type,
                             area__gte=p.area * 0.75, area__lte=p.area * 1.25).exclude(pk=p.pk)
    if p.rooms:
        base = base.filter(rooms=p.rooms)
    values, ring = [], 0
    for ring in (1, 2):
        values = [float(v) for v in base.filter(hex_r8__in=list(geo.neighbors(p.hex_r8, ring)))
                  .values_list("price_per_m2", flat=True) if v]
        if len(values) >= MIN_SIMILAR:
            break
    return sorted(values), ring


def _quantile(values, q):
    if not values:
        return None
    pos = (len(values) - 1) * q
    low = int(pos)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (pos - low)


def accuracy(count, est_ppm2, est_low, est_high):
    """Точность вывода по числу похожих и ширине интервала модели. Вернуть (уровень, причины)."""
    reasons = []
    width = (est_high - est_low) / est_ppm2 if est_ppm2 and est_low is not None and est_high is not None else None
    if width is not None:
        reasons.append(f"модель уверена {'хорошо' if width <= 0.3 else 'средне' if width <= 0.5 else 'слабо'}: "
                       f"обычный разброс оценки ±{round(width * 50)}%")
    else:
        reasons.append("оценки модели нет")
    reasons.append(f"похожих объявлений рядом: {count}" + (" — это мало" if count < 5 else ""))
    if width is not None and width <= 0.3 and count >= 12:
        return "high", reasons
    if (width is not None and width <= 0.5 and count >= 5) or count >= 12:
        return "medium", reasons
    return "low", reasons


ACCURACY_LABEL = {"high": "высокая", "medium": "средняя", "low": "низкая"}


def market_position(p):
    """Шкала «ниже рынка — выше рынка» с отметками: цена объявления, оценка модели, медиана похожих."""
    price = float(p.price_per_m2) if p.price_per_m2 else None
    if not price:
        return None
    values, ring = similar_prices(p)
    count = len(values)
    mid = median(values) if count >= 3 else None
    q1, q3 = (_quantile(values, 0.25), _quantile(values, 0.75)) if count >= 5 else (None, None)
    model = float(p.est_ppm2) if p.est_ppm2 else None
    if mid is None and model is None:
        return None
    # Середина шкалы — рынок (медиана похожих, без неё — оценка модели), края — ±на сколько дальше всех отметок.
    center = mid or model
    marks = [float(v) for v in (price, model, mid, q1, q3) if v]
    span = max(max(abs(v - center) for v in marks) * 1.25, center * 0.1)
    at = lambda v: round(min(97.0, max(3.0, 50 + 50 * (float(v) - center) / span)), 1) if v else None
    level, reasons = accuracy(count, model, p.est_low, p.est_high)
    out = {"price": price, "model": model, "median": mid, "q1": q1, "q3": q3, "count": count,
           "ring_km": "около 1 км" if ring == 1 else "около 2 км",
           "pos": {"price": at(price), "model": at(model), "median": at(mid), "q1": at(q1), "q3": at(q3)},
           # подпись у края шкалы прижимаем внутрь, чтобы она не вылезала за блок на телефоне
           "align": {k: ("l" if v < 20 else "r" if v > 80 else "c") for k, v in
                     (("price", at(price)), ("model", at(model)), ("median", at(mid))) if v is not None},
           "accuracy": level, "accuracy_label": ACCURACY_LABEL[level], "reasons": reasons,
           "vs_median": round(100 * (price / mid - 1)) if mid else None, "agree": None}
    if model and mid:
        gap = round(100 * abs(model / mid - 1))
        out["agree"] = gap <= 10
        out["gap"] = gap
        if gap > 20 and level != "low":  # два мнения сильно расходятся — высокой точности быть не может
            level = "medium" if level == "high" else "low"
            reasons.append(f"модель и похожие объявления расходятся на {gap}%")
            out.update(accuracy=level, accuracy_label=ACCURACY_LABEL[level])
    return out


def usd_rate():
    """Последний курс Нацбанка (сом за $) и его дата. Кэш на час: курс меняется раз в день."""
    def load():
        from warehouse.models import FactMacro
        from .validator import FALLBACK_USD_KGS
        row = (FactMacro.objects.filter(usd_kgs__isnull=False).order_by("-date__date")
               .values_list("usd_kgs", "date__date").first())
        return (float(row[0]), row[1]) if row else (float(FALLBACK_USD_KGS), None)
    return cache.get_or_set("usd_rate_latest", load, 3600)


def mortgage_rate():
    """Ставка для калькулятора: из макроданных, если загружена, иначе примерная."""
    def load():
        from warehouse.models import FactMacro
        value = (FactMacro.objects.filter(mortgage_rate__isnull=False).order_by("-date__date")
                 .values_list("mortgage_rate", flat=True).first())
        return float(value) if value else None
    found = cache.get_or_set("mortgage_rate_latest", load, 3600)
    return (found, True) if found else (MORTGAGE_RATE, False)


def monthly_payment(principal, annual_rate, years):
    """Аннуитетный платёж в месяц."""
    months = years * 12
    r = annual_rate / 100 / 12
    if principal <= 0:
        return 0.0
    if r == 0:
        return principal / months
    return principal * r / (1 - (1 + r) ** -months)


def mortgage(price_usd):
    """Ипотека для страницы объявления: платёж в сомах при первом взносе 30% на 15 лет."""
    if not price_usd:
        return None
    rate_kgs, rate_day = usd_rate()
    rate, from_data = mortgage_rate()
    price_kgs = float(price_usd) * rate_kgs
    pay = monthly_payment(price_kgs * (1 - MORTGAGE_DOWN / 100), rate, MORTGAGE_YEARS)
    return {"price_kgs": round(price_kgs), "monthly": round(pay, -2), "rate": rate, "rate_from_data": from_data,
            "down": MORTGAGE_DOWN, "years": MORTGAGE_YEARS, "usd_kgs": rate_kgs,
            "usd_day": rate_day.strftime("%d.%m.%Y") if rate_day else None}


# ---- сравнение: выбранные объявления хранятся в сессии, войти не нужно ----

def compare_ids(session):
    return [int(v) for v in session.get(COMPARE_KEY, []) if str(v).isdigit()][:COMPARE_MAX]


def compare_toggle(session, pk):
    """Добавить или убрать. Вернуть (добавлено ли, текст ошибки)."""
    ids = compare_ids(session)
    if pk in ids:
        ids.remove(pk)
        session[COMPARE_KEY] = ids
        return False, ""
    if len(ids) >= COMPARE_MAX:
        return False, f"Сравнивать можно не больше {COMPARE_MAX} объявлений: уберите одно из списка."
    session[COMPARE_KEY] = ids + [pk]
    return True, ""


def compare_table(props):
    """Строки таблицы сравнения и лучшие значения. props уже в порядке добавления."""
    rate_kgs, _ = usd_rate()

    def verdict(p):
        if p.est_diff_pct is None:
            return "оценки нет", ""
        d = round(abs(p.est_diff_pct))
        if d < 1:
            return "как по оценке", ""
        return (f"на {d}% {'дешевле' if p.est_diff_pct < 0 else 'дороже'} оценки",
                "good" if p.est_diff_pct <= -5 else "bad" if p.est_diff_pct >= 5 else "")

    floor = lambda p: (f"{p.floor} из {p.floors_total}" if p.floors_total else str(p.floor)) if p.floor is not None else "—"
    rows = [
        ("Цена", [f"${p.price_usd:,.0f}".replace(",", " ") for p in props], "price_usd", min),
        ("В сомах", [f"{round(p.price_usd * rate_kgs, -3):,.0f} сом".replace(",", " ") for p in props], None, None),
        ("Цена за м²", [f"${p.price_per_m2:,.0f}".replace(",", " ") for p in props], "price_per_m2", min),
        ("Оценка модели", [f"${round(p.est_ppm2 * p.area, -2):,.0f}".replace(",", " ") if p.est_ppm2 else "—" for p in props], None, None),
        ("Цена против оценки", [verdict(p)[0] for p in props], "est_diff_pct", min),
        ("Комнаты", [p.rooms or "—" for p in props], None, None),
        ("Площадь, м²", [f"{p.area:g}" for p in props], "area", max),
        ("Этаж", [floor(p) for p in props], None, None),
        ("Район", [p.district or "—" for p in props], None, None),
        ("Ремонт", [p.get_condition_display() for p in props], None, None),
        ("Материал", [p.get_material_display() for p in props], None, None),
        ("Серия", [p.series or "—" for p in props], None, None),
        ("Год постройки", [p.year_built or "—" for p in props], None, None),
        ("Опубликовано", [timezone.localtime(p.published_at).strftime("%d.%m.%Y") if p.published_at else "—" for p in props], None, None),
    ]
    out = []
    for label, cells, field, pick in rows:
        best = None
        if field and len(props) > 1:
            known = [getattr(p, field) for p in props if getattr(p, field) is not None]
            if len(known) > 1 and len(set(known)) > 1:
                best = pick(known)
        marks = [bool(best is not None and getattr(p, field) == best) for p in props] if field else [False] * len(props)
        tones = [verdict(p)[1] for p in props] if field == "est_diff_pct" else [""] * len(props)
        out.append({"label": label, "cells": list(zip(cells, marks, tones))})
    return out
