"""Данные экранов рынка и качества. Запросы только к витринам (раздел 13 ТЗ, правило 4): объявления здесь не читаются.

Каждая функция экрана возвращает словарь для шаблона; в ключе tables лежат все таблицы экрана, из них же строится CSV.
"""
import csv
import io
from collections import namedtuple
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd
import requests
from django.conf import settings
from django.core.cache import cache
from django.db.models import Count
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from scipy import stats

from config import charts
from config.charts import num
from realty.models import Property, ReviewItem
from realty.templatetags.geodom import ppm2_unit

from . import quality as quality_store
from .external import MATERIALS
from .models import (FactDistrictPriceDaily, FactForecast, FactHexPriceDaily, FactListingSnapshot, FactMacro,
                     FactMaterialPrice, FactMonthlyPrice, PipelineRun, QualityDaily)

MIN_SAMPLE = 5  # меньше 5 объявлений: вместо числа «мало данных» (раздел 13, правило 1)
MIN_CORR_MONTHS = 12  # на меньшем числе месяцев корреляция Спирмена почти ничего не значит
MIN_DISTRICTS = 2  # премия по одному району выдавала бы особенность района за премию
FEW = "мало данных"
SOURCE_DAILY = "уникальные объявления по районам на дату"
SOURCE_HEX = "уникальные объявления по участкам карты на дату"
SOURCE_SNAP = "снимок объявлений на дату"
SOURCE_MONTHLY = "цены объявлений по месяцам"
ROOMS = {"1": "1 комната", "2": "2 комнаты", "3": "3 комнаты", "4+": "4 и более", "-": "без комнат"}
TABS = [("market", "Обзор рынка"), ("market_districts", "Районы и участки"), ("market_premiums", "Ремонт и материал"),
        ("market_dynamics", "Динамика и прогноз"), ("market_compare", "Сравнение")]
# Стройматериалы против цен жилья — проверка признака для модели: только администратору, ссылка на странице «Модели».
PERIODS = [("all", "вся история"), ("6", "6 месяцев"), ("12", "12 месяцев"), ("24", "24 месяца"), ("36", "36 месяцев")]
FORECAST_QUALITY = {"beats_naive": "лучше наивного прогноза на проверке",
                    "naive_only": "только наивный прогноз: модель не обошла его на проверке",
                    "preliminary": "предварительный: истории меньше 12 месяцев",
                    "by_district": "по прогнозу района"}
REASON_TEXT = {
    "no_address": "В объявлении нет улицы и дома. Точку без адреса дома на карту не ставим, даже если координаты есть.",
    "no_house_number": "Номера дома нет, и точку не с чем сверить: её нет или такой улицы нет на карте.",
    "unparsed_address": "В поле адреса контур, массив или ориентир, а не улица и дом.",
    "outside_city": "Точка лежит за границами Бишкека.",
    "geo_mismatch": "Точка объявления далеко от дома по геокодеру. Такие адреса ждут решения в очереди проверки.",
    "placeholder_coords": "Сайт подставил одну и ту же точку-заглушку: продавец не указал место.",
    "no_price_area": "Нет цены или площади: цену за м² не посчитать.",
    "area_range": "Площадь вне диапазона 5–10 000 м².",
    "ppm2_range": "Цена за м² вне диапазона: продажа 80–15 000 $, аренда 0,5–150 $ в месяц.",
    "bad_currency": "Валюта не доллар и не сом.",
    "bad_record": "Запись источника не удалось разобрать.",
}
ADDRESS_REASONS = {"no_address", "no_house_number", "unparsed_address", "outside_city", "geo_mismatch",
                   "placeholder_coords"}

Cell = namedtuple("Cell", "value href style kind", defaults=(None, None, None))


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def listings_word(n):
    return f"{num(n)} {plural(n, 'объявление', 'объявления', 'объявлений')}"


def price(v):
    """Цена за м²: у аренды значения малы, поэтому знак после запятой."""
    return num(v, 1 if abs(v) < 100 else 0)


def spct(v, digits=1):
    return ("+" if v > 0 else "") + num(v, digits) + "%"


def month_text(m):
    return m.strftime("%m.%Y")


def sampled(value, count):
    return value if count >= MIN_SAMPLE else FEW


def _text(value, kind):
    if value is None:
        return "—"
    if value == FEW:
        return FEW
    if kind == "int":
        return num(value)
    if kind == "price":
        return price(value)
    if kind == "num1":
        return num(value, 1)
    if kind == "pct":
        return num(value, 1) + "%"
    if kind == "spct":
        return spct(value)
    if kind == "rho":
        return num(value, 2)
    if kind == "metric":
        if 0 < abs(value) < 0.001:
            return "<0,001"
        return num(value, 3 if abs(value) < 10 else 1)
    if kind == "month":
        return month_text(value)
    if kind == "date":
        return value.strftime("%d.%m.%Y")
    return str(value)


def _plain(value, kind):
    """Значение для CSV: без разделителей тысяч и с запятой, чтобы Excel понял число."""
    if value is None:
        return ""
    if isinstance(value, bool) or kind in ("text", None):
        return str(value)
    if isinstance(value, (int, float, np.floating, np.integer)):
        return str(round(float(value), 2)).removesuffix(".0").replace(".", ",")
    return _text(value, kind)


class Table:
    """Таблица блока. Одни и те же строки идут на страницу, в таблицу-двойник графика и в CSV.

    columns: [(заголовок, формат)], формат: text, int, price, num1, pct, spct, rho, metric, month, date.
    В строке значение, FEW, None или Cell для ссылки, цвета фона и своего формата.
    """

    def __init__(self, key, title, columns, rows):
        self.key, self.title, self.columns, self.rows = key, title, columns, rows
        self.csv_url = ""

    @property
    def titles(self):
        return [c[0] for c in self.columns]

    def _parts(self, row):
        for (_, kind), value in zip(self.columns, row):
            cell = value if isinstance(value, Cell) else Cell(value)
            yield cell, cell.kind or kind, kind

    @property
    def head(self):
        return [{"title": t, "num": kind != "text"} for t, kind in self.columns]

    @property
    def cells(self):
        return [[{"text": _text(c.value, kind), "few": c.value == FEW, "num": column != "text", "href": c.href,
                  "style": c.style} for c, kind, column in self._parts(r)] for r in self.rows]

    @property
    def twin(self):
        return [[_text(c.value, kind) for c, kind, _ in self._parts(r)] for r in self.rows]

    def plain(self):
        return [[_plain(c.value, kind) for c, kind, _ in self._parts(r)] for r in self.rows]


def csv_response(tables, name, only=None):
    """FR-17: заголовки по-русски, utf-8-sig и точка с запятой, иначе русский Excel откроет всё в один столбец."""
    chosen = [t for t in tables if t.key == only] or tables
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    for i, t in enumerate(chosen):
        if len(chosen) > 1:
            if i:
                writer.writerow([])
            writer.writerow([t.title])
        writer.writerow(t.titles)
        writer.writerows(t.plain())
    response = HttpResponse(out.getvalue().encode("utf-8-sig"), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="geodom-{name}.csv"'
    return response


def figure(k, v, n=""):
    """Одна ключевая цифра. v уже строка или FEW; None значит, что показателя нет."""
    return {"k": k, "v": "нет данных" if v is None else v, "n": n, "few": v in (None, FEW)}


@dataclass
class Filters:
    deal: str = "sale"
    ptype: str = "all"
    period: str = "all"
    key: int = None
    day: date = None
    dates: list = field(default_factory=list)
    types: list = field(default_factory=list)
    get: object = field(default_factory=dict)
    show_date: bool = True
    show_period: bool = True

    @property
    def unit(self):
        return ppm2_unit(self.deal)

    @property
    def months(self):
        return None if self.period == "all" else int(self.period)

    @property
    def deals(self):
        return Property.DEALS

    @property
    def periods(self):
        return PERIODS

    @property
    def deal_word(self):
        return "аренда" if self.deal == "rent" else "продажа"

    @property
    def price_word(self):
        return "Медианная плата, $ в мес" if self.deal == "rent" else "Медианная цена, $"

    @property
    def type_word(self):
        return dict(self.types).get(self.ptype, self.ptype).lower()


def key_to_date(key):
    return date(key // 10000, key // 100 % 100, key % 100)


def parse(get, show_date=True, show_period=True):
    """Фильтры экрана из GET. Неверные значения заменяются значениями по умолчанию, как и в фильтрах объявлений."""
    f = Filters(get=get, show_date=show_date, show_period=show_period)
    f.deal = get.get("deal") if get.get("deal") in dict(Property.DEALS) else "sale"
    f.period = get.get("period") if get.get("period") in dict(PERIODS) else "all"
    f.dates = list(FactDistrictPriceDaily.objects.order_by("-date_id").values_list("date_id", flat=True).distinct()[:60])
    if not f.dates:
        return f
    wanted = get.get("on", "")
    keys = {key_to_date(k).isoformat(): k for k in f.dates}
    f.key = keys.get(wanted, f.dates[0])
    f.day = key_to_date(f.key)
    f.dates = [key_to_date(k) for k in f.dates]
    labels = dict(Property.TYPES)
    present = FactDistrictPriceDaily.objects.filter(date_id=f.key, district=settings.CITY_NAME, rooms_group="all",
                                                    deal_type=f.deal).exclude(property_type="all")
    found = set(present.values_list("property_type", flat=True))
    codes = [c for c in labels if c in found]
    f.ptype = get.get("ptype") if get.get("ptype") in labels else "all"
    if f.ptype != "all" and f.ptype not in codes:
        codes.append(f.ptype)
    f.types = [("all", "Все типы")] + [(c, labels[c]) for c in codes]
    return f


def _snapshots(f):
    qs = FactListingSnapshot.objects.filter(date_id=f.key, is_clean=True, deal_type=f.deal)
    return qs if f.ptype == "all" else qs.filter(property__property_type=f.ptype)


def _districts(f, rooms="all"):
    return FactDistrictPriceDaily.objects.filter(date_id=f.key, deal_type=f.deal, property_type=f.ptype,
                                                 rooms_group=rooms)


def district_rows(f):
    """Строки районов по убыванию медианы; у районов с малой выборкой медиана всё равно есть, но её не показывают."""
    return list(_districts(f).exclude(district=settings.CITY_NAME).order_by("-median_ppm2"))


def city_row(f):
    return _districts(f).filter(district=settings.CITY_NAME).first()


def monthly(deal, ptype="all", scope="city", key=None, months=None):
    """Месячный ряд. Снимки главнее; пока их меньше трёх месяцев, берётся предварительный ряд по датам публикации."""
    rows = FactMonthlyPrice.objects.filter(scope=scope, key=key or settings.CITY_NAME, deal_type=deal,
                                           property_type=ptype).order_by("month")
    by_basis = {"snapshot": [], "published": []}
    for r in rows.values("month", "count", "median_ppm2", "p25", "p75", "basis"):
        by_basis.setdefault(r["basis"], []).append(r)
    enough = sum(1 for r in by_basis["snapshot"] if r["count"] >= MIN_SAMPLE) >= 3
    basis = "snapshot" if enough or not by_basis["published"] else "published"
    points = by_basis[basis]
    if months and points:
        points = [r for r in points if r["month"] >= shift_month(points[-1]["month"], 1 - months)]
    valid = [r for r in points if r["count"] >= MIN_SAMPLE]
    return {"basis": basis, "preliminary": basis == "published", "points": points, "valid": valid}


def shift_month(month, k):
    total = month.year * 12 + month.month - 1 + k
    return date(total // 12, total % 12 + 1, 1)


def price_index(valid, base=None):
    """Индекс цен: базовый месяц равен 100. База — заданный месяц или первый месяц с достаточной выборкой."""
    rows = [r for r in valid if base is None or r["month"] >= base]
    if not rows:
        return []
    first = rows[0]["median_ppm2"]
    return [{"month": r["month"], "index": 100 * r["median_ppm2"] / first, "count": r["count"]} for r in rows]


def is_partial(valid, day):
    return bool(valid) and valid[-1]["month"] == day.replace(day=1) and day.day < 25


def complete(valid, day):
    """Месяцы без неполного последнего: выводы по нему выдавали бы случайный скачок за изменение рынка."""
    return valid[:-1] if is_partial(valid, day) else valid


def _partial_note(valid, f):
    if is_partial(valid, f.day):
        return (f"Последний месяц неполный: данные только до {f.day:%d.%m.%Y}. На графике он есть, "
                "но вывод в заголовке считается по полным месяцам.")
    return ""


def market(f):
    unit = f.unit
    rows = {r.rooms_group: r for r in _districts_all_rooms(f)}
    total = rows.get("all")
    count = total.count if total else 0
    figures = [
        figure("Активных объявлений", num(count) if total else None, f"{f.deal_word}, {f.type_word}, без дубликатов и выбросов"),
        figure(f"Медиана цены за м², {unit}", price(total.median_ppm2) if count >= MIN_SAMPLE else (FEW if total else None)),
        figure("Медианная площадь, м²", num(total.median_area, 1) if count >= MIN_SAMPLE and total.median_area else (FEW if total else None)),
        figure(f.price_word, num(total.median_price) if count >= MIN_SAMPLE and total.median_price else (FEW if total else None)),
    ]
    present = [(g, rows[g]) for g in ROOMS if g in rows]
    table_rooms = Table("rooms", "Распределение по комнатам", [
        ("Комнаты", "text"), ("Объявлений", "int"), (f"Медиана, {unit}", "price"),
        ("Медианная площадь, м²", "num1"), (f.price_word, "int")],
        [[ROOMS[g], r.count, sampled(r.median_ppm2, r.count), sampled(r.median_area, r.count),
          sampled(r.median_price, r.count)] for g, r in present])
    top = max(present, key=lambda x: x[1].count) if present else None
    rooms_chart = {
        "title": f"Больше всего предложений в группе «{ROOMS[top[0]]}»: {num(top[1].count)} из {num(count)}" if top else "Распределение по комнатам: данных нет",
        "svg": charts.columns([ROOMS[g] for g, _ in present], [r.count for _, r in present], unit="шт.",
                              label="Распределение объявлений по комнатам") if present else None,
        "source": SOURCE_DAILY, "table": table_rooms}

    values = np.array(_snapshots(f).values_list("price_per_m2", flat=True), dtype=float)
    hist = {"title": f"Распределение цены за м²: {FEW}", "svg": None, "source": SOURCE_SNAP, "note": "",
            "table": Table("histogram", "Распределение цены за м²", [(f"От, {unit}", "price"), (f"До, {unit}", "price"), ("Объявлений", "int")], [])}
    if len(values) >= MIN_SAMPLE:
        cap = float(np.percentile(values, 99))
        shown = values[values <= cap]
        counts, edges = np.histogram(shown, bins=20)
        hist["table"].rows = [[float(edges[i]), float(edges[i + 1]), int(c)] for i, c in enumerate(counts)]
        hist["svg"] = charts.histogram([float(v) for v in shown], bins=20, unit=unit,
                                       marks={"медиана": float(np.median(values))}, label="Распределение цены за м²")
        hist["title"] = f"Половина объявлений укладывается в {price(np.percentile(values, 25))}–{price(np.percentile(values, 75))} {unit}"
        hidden = len(values) - len(shown)
        if hidden:
            hist["note"] = f"Самый дорогой 1% не показан, чтобы шкала осталась читаемой: {listings_word(hidden)} дороже {price(cap)} {unit}."

    series = monthly(f.deal, f.ptype, months=f.months)
    return {"figures": figures, "rooms": rooms_chart, "hist": hist, "line": _line_block(series, f),
            "tables": [table_rooms, hist["table"], _line_table(series, f)]}


def _districts_all_rooms(f):
    return FactDistrictPriceDaily.objects.filter(date_id=f.key, district=settings.CITY_NAME, deal_type=f.deal,
                                                 property_type=f.ptype)


def _line_table(series, f):
    return Table("monthly", "Медиана по месяцам", [("Месяц", "month"), ("Объявлений", "int"), (f"Медиана, {f.unit}", "price")],
                 [[r["month"], r["count"], sampled(r["median_ppm2"], r["count"])] for r in series["points"]])


def _line_block(series, f):
    valid, table = series["valid"], _line_table(series, f)
    block = {"table": table, "source": SOURCE_MONTHLY, "svg": None, "preliminary": series["preliminary"] and bool(valid),
             "note": _partial_note(valid, f)}
    if len(valid) < 2:
        block["title"] = "Истории мало: линию строить не из чего"
        block["note"] = ("Нужно минимум два месяца, в каждом не меньше 5 объявлений. Сейчас таких месяцев: "
                         f"{len(valid)}. Ряд наполнится, когда конвейер проработает несколько месяцев.")
        return block
    full = complete(valid, f.day)
    a, b = full[0], full[-1]
    change = 100 * (b["median_ppm2"] / a["median_ppm2"] - 1)
    block["title"] = (f"С {month_text(a['month'])} по {month_text(b['month'])} медиана изменилась на {spct(change)}: "
                      f"с {price(a['median_ppm2'])} до {price(b['median_ppm2'])} {f.unit}"
                      + (" (предварительно)" if series["preliminary"] else ""))
    block["svg"] = charts.line([{"name": "Медиана", "x": [r["month"] for r in valid], "y": [r["median_ppm2"] for r in valid]}],
                               unit=f.unit, label="Динамика медианы цены за м²")
    return block


def hex_districts(f, ids):
    """Район, в котором больше всего объявлений соты: номер соты сам по себе читателю ни о чём не говорит."""
    rows = _snapshots(f).filter(location__hex_r8__in=ids).values("location__hex_r8", "location__district") \
        .annotate(n=Count("id")).order_by("-n")
    names = {}
    for r in rows:
        if r["location__district"]:
            names.setdefault(r["location__hex_r8"], r["location__district"])
    return names


def hex_rows(f, min_count=MIN_SAMPLE):
    return list(FactHexPriceDaily.objects.filter(date_id=f.key, resolution=8, deal_type=f.deal, property_type=f.ptype,
                                                 rooms_group="all", count__gte=min_count).order_by("-median_ppm2"))


def hex_label(hex_id, district=""):
    short = hex_id.rstrip("f")[-4:]
    return f"{district or 'без района'}, сота {short}"


def _approx_note():
    """Доля приближённых районов считается при сборке качества; в старых строках её может не быть."""
    q = quality_store.get_quality() or {}
    share = q.get("district_approx_share")
    if share is None:
        return "Район у части объявлений может быть определён приближённо: по соседним объявлениям, а не из текста."
    if not share:
        return ""
    return (f"У {num(share, 0)}% объявлений район определён приближённо: источник указывает его номером без подписи, "
            "поэтому он взят по соседним объявлениям. Границы районов условны.")


def districts(f):
    unit, rows = f.unit, district_rows(f)
    good = [r for r in rows if r.count >= MIN_SAMPLE]
    top, low = (good[0], good[-1]) if good else (None, None)
    figures = [
        figure("Районов с выборкой от 5", num(len(good)) if rows else None, f"всего районов в данных: {len(rows)}"),
        figure(f"Самый дорогой, {unit}", price(top.median_ppm2) if top else None, f"{top.district}, {listings_word(top.count)}" if top else ""),
        figure(f"Самый доступный, {unit}", price(low.median_ppm2) if low else None, f"{low.district}, {listings_word(low.count)}" if low else ""),
        figure("Разница", f"{num(top.median_ppm2 / low.median_ppm2, 1)} раза" if top and low is not top else None, "дорогой район к доступному"),
    ]
    estimated = any(r.bargain_share is not None for r in rows)
    table = Table("districts", "Рейтинг районов", [
        ("Район", "text"), ("Объявлений", "int"), (f"Медиана, {unit}", "price"), ("Нижний квартиль", "price"),
        ("Верхний квартиль", "price")] + ([("Доля выгодных", "pct")] if estimated else []),
        [[Cell(r.district, _list_url(f, district=r.district)), r.count, sampled(r.median_ppm2, r.count),
          sampled(r.p25, r.count), sampled(r.p75, r.count)] + ([sampled(r.bargain_share, r.count)] if estimated else [])
         for r in good + [r for r in rows if r.count < MIN_SAMPLE]])
    rating = {"title": "Районов с достаточной выборкой нет", "svg": None, "source": SOURCE_DAILY, "table": table}
    if good:
        rating["svg"] = charts.ranked([r.district for r in good], [r.median_ppm2 for r in good], unit=unit,
                                      ranges=[(r.p25, r.p75) for r in good], label="Рейтинг районов по медиане цены за м²")
        rating["title"] = f"Дороже всего {top.district}, доступнее всего {low.district}" if low is not top else f"Хватает выборки только в районе {top.district}"

    matrix = _matrix(f, good or rows)
    bargain = _bargains(good)
    expensive, cheap = _hex_tables(f)
    return {"figures": figures, "rating": rating, "table": table, "matrix": matrix, "bargain": bargain,
            "expensive": expensive, "cheap": cheap, "approx": _approx_note(),
            "tables": [t for t in (table, matrix, bargain.get("table"), expensive, cheap) if t]}


def _list_url(f, **extra):
    query = {"deal": f.deal, **({"ptype": f.ptype} if f.ptype != "all" else {}), **extra}
    return reverse("listings") + "?" + urlencode(query)


def _matrix(f, order):
    groups = ["1", "2", "3", "4+"]
    rows = FactDistrictPriceDaily.objects.filter(date_id=f.key, deal_type=f.deal, property_type=f.ptype,
                                                 rooms_group__in=groups).exclude(district=settings.CITY_NAME)
    cell = {(r.district, r.rooms_group): r for r in rows}
    known = [r.median_ppm2 for r in cell.values() if r.count >= MIN_SAMPLE]
    lo, hi = (min(known), max(known)) if known else (0, 0)

    def one(name, group):
        r = cell.get((name, group))
        if r is None:
            return None
        if r.count < MIN_SAMPLE:
            return FEW
        bg, fg = charts.heat_cell(r.median_ppm2, lo, hi)
        return Cell(r.median_ppm2, style=f"background:{bg};color:{fg}")

    table = Table("matrix", "Район и комнаты", [("Район", "text")] + [(ROOMS[g], "price") for g in groups],
                  [[r.district] + [one(r.district, g) for g in groups] for r in order])
    return table


def _bargains(good):
    known = sorted([r for r in good if r.bargain_share is not None], key=lambda r: -r.bargain_share)
    if not known:
        return {}
    table = Table("bargain", "Доля выгодных", [("Район", "text"), ("Доля выгодных", "pct"), ("Объявлений", "int")],
                  [[r.district, r.bargain_share, r.count] for r in known])
    return {"title": f"Больше всего выгодных предложений в районе {known[0].district}: {num(known[0].bargain_share, 0)}%",
            "svg": charts.ranked([r.district for r in known], [r.bargain_share for r in known], unit="%",
                                 label="Доля выгодных предложений по районам"),
            "source": "объявления по районам и оценки GeoDom", "table": table}


def _hex_tables(f):
    rows = hex_rows(f)
    if not rows:
        return None, None
    names = hex_districts(f, [r.hex_id for r in rows])

    def make(key, title, part):
        return Table(key, title, [("Сота r8", "text"), ("Объявлений", "int"), (f"Медиана, {f.unit}", "price"),
                                  ("Нижний квартиль", "price"), ("Верхний квартиль", "price")],
                     [[Cell(hex_label(r.hex_id, names.get(r.hex_id)), _list_url(f, hex=r.hex_id)), r.count, r.median_ppm2,
                       r.p25, r.p75] for r in part])

    size = min(10, (len(rows) + 1) // 2)
    return make("hex_top", "Самые дорогие соты", rows[:size]), make("hex_low", "Самые дешёвые соты", rows[::-1][:size])


def premium(frame, column, level, base=None, min_districts=MIN_DISTRICTS):
    """Премия по разделу 13: разница медиан цены за м² внутри района, усреднённая по районам с весами по числу объявлений.

    frame: столбцы district, ppm2 и column. base=None сравнивает со всеми остальными объявлениями района.
    Район входит, только если в обеих группах не меньше 5 объявлений. Иначе None: выборка недостаточна.
    """
    diffs, shares, weights, used = [], [], [], 0
    codes, names = pd.factorize(frame["district"])
    groups, prices = frame[column].to_numpy(dtype=object), frame["ppm2"].to_numpy(dtype=float)
    is_level = groups == level
    is_base = ~is_level if base is None else groups == base
    for i in range(len(names)):
        here = codes == i
        a, b = prices[here & is_level], prices[here & is_base]
        if len(a) < MIN_SAMPLE or len(b) < MIN_SAMPLE:
            continue
        middle_a, middle_b = np.median(a), np.median(b)
        diffs.append(middle_a - middle_b)
        shares.append(100 * (middle_a / middle_b - 1))
        weights.append(len(a) + len(b))
        used += len(a)
    if len(diffs) < min_districts:
        return None
    return {"value": float(np.average(diffs, weights=weights)), "pct": float(np.average(shares, weights=weights)),
            "districts": len(diffs), "count": used}


def _premium_frame(f):
    rows = _snapshots(f).exclude(location__district="").values_list(
        "location__district", "property__condition", "property__material", "property__builder",
        "property__complex_name", "price_per_m2")
    return pd.DataFrame(list(rows), columns=["district", "condition", "material", "builder", "complex", "ppm2"])


def _premium_block(f, frame, column, labels, key, title):
    known = frame[frame[column] != "unknown"] if len(frame) else frame
    if not len(known):
        return {"title": f"{title}: данных нет", "svg": None, "source": SOURCE_SNAP, "note": "", "table": None}
    base = known[column].value_counts().idxmax()
    results = []
    for level, _ in known[column].value_counts().items():
        if level != base:
            results.append((level, premium(known, column, level, base), int((known[column] == level).sum())))
    done = sorted([r for r in results if r[1]], key=lambda r: -r[1]["value"])
    rows = [[labels.get(level, level), p["value"], p["pct"], p["districts"], p["count"]] for level, p, _ in done]
    rows += [[labels.get(level, level), FEW, FEW, None, n] for level, p, n in results if not p]
    table = Table(key, f"{title}: разница с «{labels.get(base, base)}»", [
        ("Значение", "text"), (f"Премия, {f.unit}", "num1"), ("Премия, %", "spct"), ("Районов в расчёте", "int"), ("Объявлений", "int")], rows)
    block = {"table": table, "source": SOURCE_SNAP, "svg": None, "base": labels.get(base, base)}
    if done:
        best = done[0]
        word = "дороже" if best[1]["value"] >= 0 else "дешевле"
        block["title"] = (f"«{labels.get(best[0], best[0])}» {word} «{labels.get(base, base)}» на "
                          f"{price(abs(best[1]['value']))} {f.unit} внутри одного района")
        block["svg"] = charts.ranked([labels.get(r[0], r[0]) for r in done], [r[1]["value"] for r in done], unit=f.unit,
                                     label=title)
    else:
        block["title"] = f"{title}: выборки недостаточны, премия не показана"
    return block


def _names_table(f, frame, column, key, title, word):
    """ЖК и застройщики: разница с остальными объявлениями того же района."""
    if not len(frame):
        return None
    named = frame[frame[column] != ""]
    if not len(named):
        return None
    rows = []
    # Двадцать самых крупных, и только их районы: премия по всем названиям и всем районам на большом наборе считалась бы минуты.
    for name, n in named[column].value_counts().head(20).items():
        if n < MIN_SAMPLE:
            break
        own = named.loc[named[column] == name]
        p = premium(frame[frame["district"].isin(own["district"].unique())], column, name, min_districts=1)
        rows.append([name, int(n), float(own["ppm2"].median()), p["value"] if p else FEW, p["pct"] if p else FEW])
    rows.sort(key=lambda r: -r[2])
    return Table(key, title, [(word, "text"), ("Объявлений", "int"), (f"Медиана, {f.unit}", "price"),
                              (f"Разница с районом, {f.unit}", "num1"), ("Разница, %", "spct")], rows)


def premiums(f):
    frame = _premium_frame(f)
    condition = _premium_block(f, frame, "condition", dict(Property.CONDITIONS), "condition", "Ремонт")
    material = _premium_block(f, frame, "material", dict(Property.MATERIALS), "material", "Материал")
    complexes = _names_table(f, frame, "complex", "complexes", "Жилые комплексы", "ЖК")
    builders = _names_table(f, frame, "builder", "builders", "Застройщики", "Застройщик")
    has_builders = bool(len(frame) and (frame["builder"] != "").any())
    tables = [t for t in (condition["table"], material["table"], complexes, builders) if t]
    return {"condition": condition, "material": material, "complexes": complexes, "builders": builders,
            "has_builders": has_builders, "tables": tables, "n": len(frame)}


def macro_months():
    """Курс и ставки помесячно: последнее известное значение месяца."""
    out = {"usd_kgs": {}, "policy_rate": {}, "mortgage_rate": {}}
    for r in FactMacro.objects.order_by("date_id").values("date__date", "usd_kgs", "policy_rate", "mortgage_rate"):
        month = r["date__date"].replace(day=1)
        for name, part in out.items():
            if r[name] is not None:
                part[month] = r[name]
    return out


MACRO_LABELS = {"usd_kgs": "Курс доллара", "policy_rate": "Учётная ставка", "mortgage_rate": "Ставка по ипотеке"}


def _macro_block(f, series):
    """Цена, курс и ставка индексами на одной шкале: база общая, вторая ось не нужна."""
    valid = series["valid"]
    months = {r["month"] for r in valid}
    macro = macro_months()
    usable, common = {}, set(months)
    # Только месяцы, общие для всех рядов: иначе у рядов окажется разная база и сравнение потеряет смысл.
    for name, part in sorted(macro.items(), key=lambda kv: -len(months & set(kv[1]))):
        if len(common & set(part)) >= 3:
            usable[name] = part
            common &= set(part)
    known = ", ".join(f"{MACRO_LABELS[n].lower()}: {len(p)}" for n, p in macro.items())
    empty = {"title": "Сравнить с курсом и ставкой пока нельзя", "svg": None, "source": "курс и ставки Нацбанка, цены объявлений по месяцам",
             "table": None, "note": (f"Для сравнения нужно минимум три общих месяца с рядом цены. Месяцев в витрине сейчас: {known}. "
                                     "Курс копится со временем, ставки загружает администратор.")}
    if not usable:
        return empty
    base = min(common)
    index = price_index(valid, base)
    if len(index) < 2:
        return empty
    x = [r["month"] for r in index]
    lines = [{"name": "Цена за м²", "x": x, "y": [r["index"] for r in index]}]
    rows = {r["month"]: [r["month"], r["index"]] for r in index}
    columns = [("Месяц", "month"), ("Цена за м², индекс", "num1")]
    for name, part in usable.items():
        ys = [100 * part[m] / part[base] if m in part else None for m in x]
        lines.append({"name": MACRO_LABELS[name], "x": x, "y": ys})
        columns.append((f"{MACRO_LABELS[name]}, индекс", "num1"))
        for m, y in zip(x, ys):
            rows[m].append(y)
    table = Table("macro", "Цена, курс и ставки индексами", columns, [rows[m] for m in x])
    change = {line["name"]: next(v for v in reversed(line["y"]) if v is not None) for line in lines}
    leader = max(change, key=change.get)
    title = (f"С {month_text(base)} быстрее всего росло: {leader.lower()}, индекс {num(change[leader], 1)}"
             if change[leader] >= 100 else f"С {month_text(base)} все показатели снизились")
    return {"title": title, "svg": charts.line(lines, unit="индекс", label="Цена за м², курс и ставка, индексы"),
            "source": "курс и ставки Нацбанка, цены объявлений по месяцам", "table": table, "note": ""}


def _forecast_block(f, series):
    latest = FactForecast.objects.filter(scope="city", key=settings.CITY_NAME, deal_type=f.deal).order_by("-created_on").first()
    if not latest:
        return None
    rows = list(FactForecast.objects.filter(scope="city", key=settings.CITY_NAME, deal_type=f.deal,
                                            created_on=latest.created_on).order_by("target_month"))
    # Неполный текущий месяц в факт не берём: прогноз начинается с него, иначе линия обрывается вниз.
    first = rows[0].target_month if rows else None
    valid = [r for r in series["valid"] if first is None or r["month"] < first][-12:]
    table = Table("forecast", "Прогноз медианы", [("Месяц", "month"), ("Горизонт, мес", "int"), (f"Прогноз, {f.unit}", "price"),
                                                  ("Нижняя граница", "price"), ("Верхняя граница", "price"), ("Качество", "text")],
                  [[r.target_month, r.horizon, r.ppm2_pred, r.ppm2_low, r.ppm2_high,
                    FORECAST_QUALITY.get(r.quality, r.quality)] for r in rows])
    last = rows[-1]
    lines = []
    if valid:
        lines.append({"name": "Факт", "x": [r["month"] for r in valid], "y": [r["median_ppm2"] for r in valid]})
    head = [valid[-1]] if valid else []
    x = [r["month"] for r in head] + [r.target_month for r in rows]
    y0 = [r["median_ppm2"] for r in head]
    lines.append({"name": "Прогноз", "x": x, "y": y0 + [r.ppm2_pred for r in rows], "dashed": True,
                  "lo": y0 + [r.ppm2_low for r in rows], "hi": y0 + [r.ppm2_high for r in rows]})
    return {"title": f"Прогноз на {month_text(last.target_month)}: {price(last.ppm2_pred)} {f.unit}, интервал {price(last.ppm2_low)}–{price(last.ppm2_high)}",
            "svg": charts.line(lines, unit=f.unit, label="Факт и прогноз медианы цены за м²"),
            "source": "прогноз GeoDom и цены объявлений по месяцам", "table": table,
            "quality": FORECAST_QUALITY.get(last.quality, last.quality), "version": last.model_version,
            "all_types": f.ptype != "all"}


def dynamics(f):
    series = monthly(f.deal, f.ptype, months=f.months)
    index = price_index(series["valid"])
    table = Table("index", "Индекс цен", [("Месяц", "month"), ("Индекс", "num1"), ("Объявлений", "int")],
                  [[r["month"], r["index"], r["count"]] for r in index])
    full = complete(index, f.day)
    last = full[-1] if full else None
    block = {"table": table, "source": SOURCE_MONTHLY, "svg": None, "preliminary": series["preliminary"] and bool(index),
             "note": _partial_note(series["valid"], f)}
    if len(full) >= 2:
        block["title"] = (f"К {month_text(last['month'])} индекс {num(last['index'], 1)} при базе 100 в {month_text(index[0]['month'])}: "
                          f"{len(full)} {plural(len(full), 'полный месяц', 'полных месяца', 'полных месяцев')}"
                          + (" (предварительно)" if series["preliminary"] else ""))
        block["svg"] = charts.line([{"name": "Индекс цен", "x": [r["month"] for r in index], "y": [r["index"] for r in index]}],
                                   unit="индекс", label="Индекс цен, базовый месяц равен 100")
    else:
        block["title"] = "Истории мало: индекс строить не из чего"
        block["note"] = f"Месяцев с выборкой от 5 объявлений: {len(index)}. Нужно минимум два."
    forecast = _forecast_block(f, monthly(f.deal, "all"))
    macro = _macro_block(f, series)
    figures = [
        figure("Индекс последнего полного месяца", num(last["index"], 1) if last else None,
               f"{month_text(last['month'])}, база 100 в {month_text(index[0]['month'])}" if last else ""),
        figure("Месяцев в ряду", num(len(index)) if index else None, "с выборкой от 5 объявлений"),
        figure("Основа ряда", ("снимки" if series["basis"] == "snapshot" else "даты публикации") if index else None,
               "предварительный ряд" if series["preliminary"] else "собственные снимки"),
    ]
    tables = [t for t in (table, forecast and forecast["table"], macro["table"]) if t]
    return {"figures": figures, "index": block, "forecast": forecast, "macro": macro, "tables": tables}


def lag_correlation(material, housing, lag):
    """Спирмен между материалом и жильём, материал взят на lag месяцев раньше. (ρ или None, число месяцев)."""
    pairs = [(material[shift_month(m, -lag)], v) for m, v in housing.items() if shift_month(m, -lag) in material]
    if len(pairs) < MIN_CORR_MONTHS:
        return None, len(pairs)
    a, b = zip(*pairs)
    if len(set(a)) < 2 or len(set(b)) < 2:
        return None, len(pairs)
    return float(stats.spearmanr(a, b).statistic), len(pairs)


def material_months(months=None):
    """{код: {месяц: цена}}: последняя цена месяца, опционально только за последние months месяцев."""
    series = {}
    rows = FactMaterialPrice.objects.order_by("date_id").values_list("material__code", "date__date", "price_kgs")
    for code, day, value in rows:
        series.setdefault(code, {})[day.replace(day=1)] = value
    if months:
        for code, part in series.items():
            start = shift_month(max(part), 1 - months)
            series[code] = {m: v for m, v in part.items() if m >= start}
    return series


def correlations(series, housing):
    """Строки для экрана и API: материал, ρ при сдвиге 0-6 и число месяцев при каждом сдвиге."""
    out = []
    for code, part in series.items():
        out.append({"code": code, "name": MATERIALS.get(code, (code,))[0],
                    "lags": [dict(zip(("rho", "months"), lag_correlation(part, housing, lag)), lag=lag) for lag in range(7)]})
    return out


def construction(f):
    series = material_months(f.months)
    if not series:
        return {"empty": True, "codes": [(c, v[0], v[1]) for c, v in MATERIALS.items()], "tables": []}
    housing_series = monthly(f.deal, f.ptype, months=f.months)
    housing = {r["month"]: r["median_ppm2"] for r in housing_series["valid"]}
    codes = [c for c in MATERIALS if c in series]
    lines = []
    rows = {}
    for code in codes:
        part = sorted(series[code].items())
        first = part[0][1]
        xs = [m for m, _ in part]
        lines.append({"name": MATERIALS[code][0], "x": xs, "y": [100 * v / first for _, v in part]})
        for m, v in part:
            rows.setdefault(m, {})[code] = 100 * v / first
    table = Table("materials", "Индексы материалов", [("Месяц", "month")] + [(MATERIALS[c][0], "num1") for c in codes],
                  [[m] + [rows[m].get(c) for c in codes] for m in sorted(rows)])
    final = {line["name"]: line["y"][-1] for line in lines}
    leader = max(final, key=final.get)
    months_n = len(rows)
    chart = {"title": f"За {months_n} {plural(months_n, 'месяц', 'месяца', 'месяцев')} сильнее всего изменился показатель «{leader}»: индекс {num(final[leader], 1)}",
             "svg": charts.line(lines, unit="индекс", label="Индексы цен материалов"), "source": "цены строительных материалов" + _material_sources(),
             "table": table}
    corr = correlations(series, housing)
    corr_rows, best = [], None
    for item in corr:
        row = [item["name"]]
        for x in item["lags"]:
            row.append(FEW if x["rho"] is None else x["rho"])
            if x["rho"] is not None and (best is None or abs(x["rho"]) > abs(best[1]["rho"])):
                best = (item["name"], x)
        sizes = [x["months"] for x in item["lags"]]
        row.append(f"{min(sizes)}–{max(sizes)}" if min(sizes) != max(sizes) else str(sizes[0]))
        corr_rows.append(row)
    corr_table = Table("correlation", "Корреляция Спирмена с ценой жилья",
                       [("Материал", "text")] + [(f"Сдвиг {k}", "rho") for k in range(7)] + [("Месяцев в выборке", "text")], corr_rows)
    corr_title = (f"Сильнее всего связан показатель «{best[0]}» при сдвиге {best[1]['lag']} мес.: ρ = {num(best[1]['rho'], 2)} на {best[1]['months']} месяцах"
                  if best else f"Корреляцию считать рано: меньше {MIN_CORR_MONTHS} общих месяцев с рядом жилья")
    values = [x["rho"] for item in corr for x in item["lags"] if x["rho"] is not None]
    flat = bool(values) and max(values) - min(values) < 0.05
    return {"empty": False, "chart": chart, "corr": corr_table, "corr_title": corr_title, "flat": flat, "preliminary": housing_series["preliminary"],
            "min_months": MIN_CORR_MONTHS, "tables": [table, corr_table]}


def _material_sources():
    names = set(FactMaterialPrice.objects.values_list("source", flat=True).distinct()[:5]) - {""}
    return ", ".join(sorted(names)) or "источник не указан"


def compare(f):
    by = "hex" if f.get.get("by") == "hex" else "district"
    city = city_row(f)
    if by == "district":
        rows = district_rows(f)
        options = [(r.district, f"{r.district} ({r.count})") for r in rows]
        found = {r.district: r for r in rows}
        names = {r.district: r.district for r in rows}
    else:
        rows = sorted(hex_rows(f), key=lambda r: -r.count)[:40]
        where = hex_districts(f, [r.hex_id for r in rows])
        names = {r.hex_id: hex_label(r.hex_id, where.get(r.hex_id)) for r in rows}
        options = [(r.hex_id, f"{names[r.hex_id]} ({r.count})") for r in rows]
        found = {r.hex_id: r for r in rows}
    asked = [x for x in dict.fromkeys(f.get.getlist("item")) if x in found]
    too_many = len(asked) > 5
    chosen = asked[:5]
    result = {"by": by, "options": options, "chosen": chosen, "too_many": too_many, "table": None, "chart": None,
              "tables": [], "ask": len(chosen) < 2}
    if result["ask"]:
        return result
    objs = [found[x] for x in chosen]
    metric_rows = [
        ("Объявлений", "int", lambda r: r.count),
        (f"Медиана, {f.unit}", "price", lambda r: sampled(r.median_ppm2, r.count)),
        ("Нижний квартиль", "price", lambda r: sampled(r.p25, r.count)),
        ("Верхний квартиль", "price", lambda r: sampled(r.p75, r.count)),
        ("К медиане города", "spct", lambda r: sampled(100 * (r.median_ppm2 / city.median_ppm2 - 1), r.count) if city else None),
        ("Медианная площадь, м²", "num1", lambda r: sampled(r.median_area, r.count)),
        (f.price_word, "int", lambda r: sampled(r.median_price, r.count)),
        ("Доля выгодных", "pct", lambda r: sampled(getattr(r, "bargain_share", None), r.count)),
    ]
    if not any(getattr(r, "bargain_share", None) is not None for r in objs):
        metric_rows.pop()  # оценок нет: строка из одних прочерков ни о чём не говорит
    table = Table("compare", "Сравнение", [("Показатель", "text")] + [(names[x], "num1") for x in chosen] + [("Весь город", "num1")],
                  [[title] + [Cell(fn(r), kind=kind) for r in objs] + [Cell(fn(city) if city else None, kind=kind)]
                   for title, kind, fn in metric_rows])
    good = sorted([(names[x], found[x]) for x in chosen if found[x].count >= MIN_SAMPLE], key=lambda p: -p[1].median_ppm2)
    chart = {"title": "В выбранных местах мало объявлений: сравнивать медианы нельзя", "svg": None,
             "source": SOURCE_HEX if by == "hex" else SOURCE_DAILY, "table": table}
    if len(good) >= 2:
        a, b = good[0], good[-1]
        chart["title"] = f"Дороже всех {a[0]}, {price(a[1].median_ppm2)} {f.unit}; доступнее всех {b[0]}, {price(b[1].median_ppm2)} {f.unit}: разница {num(100 * (a[1].median_ppm2 / b[1].median_ppm2 - 1), 0)}%"
        chart["svg"] = charts.ranked([n for n, _ in good], [r.median_ppm2 for _, r in good], unit=f.unit,
                                     ranges=[(r.p25, r.p75) for _, r in good], label="Сравнение медиан")
    return {**result, "table": table, "chart": chart, "tables": [table]}


def airflow_status():
    """FR-14: статус потоков из Airflow, если он настроен. Ошибка соединения не должна ломать страницу качества."""
    url = settings.AIRFLOW_API_URL
    if not url:
        return None

    def load():
        try:
            answer = requests.get(url.rstrip("/") + "/dags", params={"limit": 20}, timeout=1.5,
                                  headers={"User-Agent": settings.PROJECT_UA})
            answer.raise_for_status()
            return {"dags": [{"id": d.get("dag_id"), "paused": d.get("is_paused")} for d in answer.json().get("dags", [])]}
        except (requests.RequestException, ValueError, AttributeError) as e:
            return {"error": f"{type(e).__name__}"}
    return cache.get_or_set("airflow_status", load, 60)


def _runs_table():
    """Последний запуск каждого шага: журнал читается и без Airflow."""
    latest = {}
    for run in PipelineRun.objects.all()[:500]:
        latest.setdefault((run.dag, run.task, run.source), run)
    rows = [[r.dag, r.task, r.source or "—", r.get_status_display(), r.run_date, r.rows,
             timezone.localtime(r.finished_at).date() if r.finished_at else None, (r.message or "")[:120]]
            for r in sorted(latest.values(), key=lambda r: (r.dag, r.task, r.source))]
    return Table("runs", "Последний запуск каждого шага", [
        ("Поток", "text"), ("Шаг", "text"), ("Источник", "text"), ("Статус", "text"), ("Дата данных", "date"),
        ("Строк", "int"), ("Завершён", "date"), ("Сообщение", "text")], rows)


DRIFT_COLUMNS = {"price_per_m2": "цена за м²", "area": "площадь"}


def _drift_table(q):
    rows = []
    for deal, label in Property.DEALS:
        for column, word in DRIFT_COLUMNS.items():
            d = (q.get("drift") or {}).get(deal, {}).get(column)
            if d:
                rows.append([label, word, d["n_recent"], d["n_base"], d["statistic"], d["pvalue"], d["status"]])
    return Table("drift", "Дрейф", [("Сделка", "text"), ("Показатель", "text"), ("Объявлений за неделю", "int"),
                                    ("Объявлений за прошлые 4 недели", "int"), ("Статистика KS", "metric"), ("p-значение", "metric"),
                                    ("Статус", "text")], rows)


def quality(get):
    """Экран качества. Цифры только из warehouse.quality."""
    wanted = get.get("date", "")
    dates = list(QualityDaily.objects.order_by("-date").values_list("date", flat=True)[:60])
    day = next((d for d in dates if d.isoformat() == wanted), None)
    q = quality_store.get_quality(day)
    window = "week" if get.get("window") == "week" else "day"
    runs = _runs_table()
    base = {"dates": dates, "window": window, "airflow": airflow_status(), "runs": runs, "tables": [runs]}
    if not q:
        return {**base, "q": None}
    rejected = q["rejected"][window]
    reasons = sorted([r for r in rejected["reasons"] if r["count"]], key=lambda r: -r["count"])
    reason_table = Table("reasons", "Почему объявления отброшены", [
        ("Причина", "text"), ("Объявлений", "int"), ("Доля просмотренных", "pct"), ("Что это значит", "text")],
        [[r["label"], r["count"], r["share"], REASON_TEXT.get(r["code"], "")] for r in reasons])
    address = sum(r["count"] for r in reasons if r["code"] in ADDRESS_REASONS)
    viewed, accepted, total = q["viewed"], q["accepted"], q["rejected"]["day"]["total"]
    share = 100 * accepted / viewed if viewed else None
    figures = [
        figure("Просмотрено", num(viewed), "принято и отброшено за день"),
        figure("Принято", num(accepted), f"{num(share, 1)}% просмотренных" if share is not None else ""),
        figure("Отброшено", num(total), f"{num(q['rejected']['day']['share'], 1)}% просмотренных" if q["rejected"]["day"]["share"] is not None else ""),
        figure("Надёжные координаты", _opt_pct(q["reliable_geo_share"]), "среди уникальных"),
        figure("Дубликаты", _opt_pct(q["duplicates_share"]), "среди принятых"),
        figure("Выбросы", _opt_pct(q["outliers_share"]), "среди уникальных"),
    ]
    rate_rows = []
    for source, c in q["counts"].items():
        rate_rows.append([dict(Property.SOURCES).get(source, source), c["viewed"], c["accepted"], c["rejected"],
                          100 * c["accepted"] / c["viewed"] if c["viewed"] else None, q["freshness_hours"].get(source)])
    sources = Table("sources", "Источники", [("Источник", "text"), ("Просмотрено", "int"), ("Принято", "int"), ("Отброшено", "int"),
                                             ("Доля принятых", "pct"), ("Часов со сбора", "num1")], rate_rows)
    reason_chart = {
        "title": (f"Из-за правила адреса отброшено {num(address)} из {num(rejected['total'])} пропущенных объявлений"
                  if rejected["total"] else "Отброшенных объявлений нет"),
        "svg": charts.ranked([r["label"] for r in reasons], [r["count"] for r in reasons], unit="шт.", label="Причины пропуска") if reasons else None,
        "source": "журнал пропусков RejectedListing", "table": reason_table}
    done = {"price": "Цена", "area": "Площадь", "rooms": "Комнаты", "floor": "Этаж", "condition": "Ремонт", "material": "Материал"}
    filled = [(done[k], v) for k, v in q["completeness"].items() if v is not None]
    filled.sort(key=lambda x: -x[1])
    completeness_table = Table("completeness", "Полнота полей", [("Поле", "text"), ("Заполнено среди принятых", "pct")], [list(x) for x in filled])
    completeness = {"title": f"Чаще всего пропускают поле «{filled[-1][0]}»: заполнено {num(filled[-1][1], 1)}%" if filled else "Полноту считать не из чего",
                    "svg": charts.ranked([x[0] for x in filled], [x[1] for x in filled], unit="%", label="Полнота полей", row=24) if filled else None,
                    "source": "метрики QualityDaily", "table": completeness_table}
    drift_table = _drift_table(q)
    statuses = [row[-1] for row in drift_table.rows]
    if "дрейф" in statuses:
        drift_title, drift_warn = "Распределение сдвинулось: модель могла устареть", True
    elif statuses and all(s == "мало данных" for s in statuses):
        drift_title, drift_warn = "Дрейф пока не проверить: сравнивать не с чем", False
    elif "мало данных" in statuses:
        drift_title, drift_warn = "Где выборки хватает, сдвига нет; остальное проверить нельзя", False
    else:
        drift_title, drift_warn = "Сдвига распределений не найдено", False
    queues = Table("queues", "Очереди проверки", [("Очередь", "text"), ("Ждёт решения", "int")],
                   [[label, q["review_open"].get(kind, 0)] for kind, label in ReviewItem.KINDS])
    history = _history_chart()
    tables = [reason_table, sources, completeness_table, drift_table, queues, runs] + ([history["table"]] if history["svg"] else [])
    return {**base, "q": q, "day": date.fromisoformat(q["date"]), "figures": figures, "reasons": reason_chart, "address": address,
            "viewed_window": rejected["viewed"], "total_window": rejected["total"], "accepted": accepted, "sources": sources,
            "completeness": completeness, "drift": drift_table, "drift_title": drift_title, "drift_warn": drift_warn,
            "queues": queues, "history": history, "tables": tables, "collect_off": not settings.ENABLED_SOURCES,
            "threshold": settings.GEO_MAX_DISCREPANCY_M}


def _opt_pct(v):
    return None if v is None else num(v, 1) + "%"


def _history_chart():
    rows = quality_store.quality_history(60)
    names = {"reliable_geo_share": "Надёжные координаты", "duplicates_share": "Дубликаты", "outliers_share": "Выбросы"}
    table = Table("history", "История метрик", [("Дата", "date")] + [(v, "pct") for v in names.values()],
                  [[date.fromisoformat(r["date"])] + [r.get(k) for k in names] for r in rows])
    block = {"table": table, "source": "метрики QualityDaily", "svg": None, "days": len(rows)}
    if len(rows) < 2:
        block["title"] = f"Истории метрик пока нет: посчитан {len(rows)} {plural(len(rows), 'день', 'дня', 'дней')}"
        return block
    x = [date.fromisoformat(r["date"]) for r in rows]
    block["svg"] = charts.line([{"name": v, "x": x, "y": [r.get(k) for r in rows]} for k, v in names.items()], unit="%", label="История метрик качества")
    last = rows[-1].get("reliable_geo_share")
    block["title"] = f"За {len(rows)} дней доля надёжных координат пришла к {num(last, 1)}%" if last is not None else "История метрик качества"
    return block
