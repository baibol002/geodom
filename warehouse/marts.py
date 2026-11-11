"""Витрины gold (разделы 6 и 7 ТЗ). Дневные таблицы строятся только из silver, месячные только из снимков."""
from datetime import date

import pandas as pd
from django.conf import settings
from django.db import transaction
from django.db.models import Max

from realty.models import Property

from . import lake
from .engine import district_stats, group_apply, monthly_stats, price_stats
from .models import (DimBuilder, DimDate, DimLocation, DimProperty, DimSource, FactDistrictPriceDaily,
                     FactHexPriceDaily, FactListingSnapshot, FactMonthlyPrice)

SILVER_COLUMNS = ["property_id", "source", "external_id", "city", "deal_type", "property_type", "rooms", "floor",
                  "floors_total", "condition", "material", "builder", "complex_name", "price_usd", "area",
                  "price_per_m2", "district", "lat", "lng", "geo_precision", "hex_r7", "hex_r8", "hex_r9",
                  "is_outlier", "geo_suspect", "duplicate_of_id", "published_at", "first_seen_at"]
_PRICE_COLUMNS = "count long, median_ppm2 double, p25 double, p75 double, mean_ppm2 double, " \
                 "median_area double, median_price double"
HEX_KEYS = ["resolution", "hex_id", "deal_type", "property_type", "rooms_group"]
HEX_SCHEMA = "resolution long, hex_id string, deal_type string, property_type string, rooms_group string, " \
             + _PRICE_COLUMNS
DISTRICT_KEYS = ["district", "deal_type", "property_type", "rooms_group"]
DISTRICT_SCHEMA = "district string, deal_type string, property_type string, rooms_group string, " \
                  + _PRICE_COLUMNS + ", bargain_share double"
MONTHLY_KEYS = ["scope", "key", "deal_type", "property_type", "month"]
MONTHLY_SCHEMA = "scope string, key string, deal_type string, property_type string, month long, " \
                 "count long, median_ppm2 double, p25 double, p75 double"
_LOCATION = ["hex_r7", "hex_r8", "hex_r9", "district", "city", "geo_precision"]
_PROPERTY = ["property_type", "rooms_group", "floor_group", "condition", "material", "builder", "complex_name"]


def date_key(day):
    return day.year * 10000 + day.month * 100 + day.day


def dim_date(day):
    obj, _ = DimDate.objects.get_or_create(date_key=date_key(day), defaults={
        "date": day, "year": day.year, "month": day.month, "day": day.day, "weekday": day.weekday()})
    return obj


def latest_date():
    """Дата последнего снимка: её показывают дашборды как «данные на дату». None, если снимков нет."""
    key = FactListingSnapshot.objects.aggregate(m=Max("date_id"))["m"]
    return date(key // 10000, key // 100 % 100, key % 100) if key else None


def _text(s, empty=""):
    return s.astype(object).where(s.notna(), empty).astype(str)


def _flag(s):
    return s.astype("boolean").fillna(False).astype(bool)


def _local(s):
    """Дата и время из silver в местном времени без пояса: строка без пояса считается UTC."""
    return pd.to_datetime(s, utc=True, errors="coerce", format="ISO8601").dt.tz_convert(settings.TIME_ZONE) \
        .dt.tz_localize(None)


def _rooms_group(rooms):
    if pd.isna(rooms) or rooms < 1:
        return "-"
    return "4+" if rooms >= 4 else str(int(rooms))


def _floor_group(floor, total):
    if pd.isna(floor):
        return "-"
    if floor <= 1:
        return "первый"
    if pd.isna(total):
        return "-"
    return "последний" if floor >= total else "средний"


def prepare(raw):
    """Привести silver к типам витрин и добавить группы. Чистый состав отмечен столбцом is_clean."""
    missing = [c for c in SILVER_COLUMNS if c not in raw.columns]
    if missing:
        raise ValueError(f"В silver нет столбцов: {', '.join(missing)}")
    d = raw.drop_duplicates("property_id", keep="last").copy()
    for c in ["source", "deal_type", "property_type", "builder", "complex_name", "district",
              "hex_r7", "hex_r8", "hex_r9"]:
        d[c] = _text(d[c])
    d["city"] = _text(d["city"], settings.CITY_NAME)
    d["condition"] = _text(d["condition"], "unknown")
    d["material"] = _text(d["material"], "unknown")
    d["geo_precision"] = _text(d["geo_precision"], "none")
    for c in ["rooms", "floor", "floors_total", "price_usd", "area", "price_per_m2"]:
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["rooms_group"] = d["rooms"].map(_rooms_group)
    d["floor_group"] = [_floor_group(f, t) for f, t in zip(d["floor"], d["floors_total"])]
    d["is_outlier"], d["geo_suspect"] = _flag(d["is_outlier"]), _flag(d["geo_suspect"])
    d["is_duplicate"] = pd.to_numeric(d["duplicate_of_id"], errors="coerce").notna()
    d["is_clean"] = ~(d["is_duplicate"] | d["is_outlier"] | d["geo_suspect"])
    return d


def _with_all(d):
    """Каждая строка входит и в свою группу, и в группы all: так all считается той же функцией."""
    types = pd.concat([d, d.assign(property_type="all")], ignore_index=True)
    return pd.concat([types, types.assign(rooms_group="all")], ignore_index=True)


def hex_prices(clean, engine=None):
    """Агрегаты сот r7, r8, r9 по сделке, типу и группе комнат. Строки без соты не участвуют."""
    rows = pd.concat([clean.assign(resolution=r, hex_id=clean[f"hex_r{r}"]) for r in settings.HEX_RESOLUTIONS],
                     ignore_index=True)
    rows = rows.loc[rows["hex_id"] != "", HEX_KEYS + ["price_per_m2", "area", "price_usd"]]
    return group_apply(_with_all(rows), HEX_KEYS, price_stats, HEX_SCHEMA, engine)


def district_prices(clean, engine=None):
    """Агрегаты районов и города: город записан строкой district=<название города>."""
    named = clean[(clean["district"] != "") & (clean["district"] != clean["city"])]
    rows = pd.concat([named, clean.assign(district=clean["city"])], ignore_index=True)
    rows = rows[DISTRICT_KEYS + ["price_per_m2", "area", "price_usd", "est_diff_pct"]]
    return group_apply(_with_all(rows), DISTRICT_KEYS, district_stats, DISTRICT_SCHEMA, engine)


def _records(frame):
    """Строки таблицы для модели: NaN в базу не пишем, столбец с пустым значением станет NULL."""
    return frame.astype(object).where(frame.notna(), None).to_dict("records")


def _keys_of(model, frame, columns):
    """Записать недостающие строки измерения и вернуть {кортеж значений: id}. Прошлые строки не меняются."""
    rows = frame[columns].drop_duplicates()
    model.objects.bulk_create([model(**r) for r in rows.to_dict("records")], ignore_conflicts=True, batch_size=2000)
    return {tuple(v[1:]): v[0] for v in model.objects.values_list("id", *columns)}


def _estimates(key):
    """Оценка есть только у текущего состояния объявления, поэтому в снимок её кладём для последней даты.

    При пересборке прошлой даты сохраняется то, что было записано тогда.
    """
    last = FactListingSnapshot.objects.aggregate(m=Max("date_id"))["m"]
    if last is None or key >= last:
        return dict(Property.objects.exclude(est_diff_pct=None).values_list("id", "est_diff_pct"))
    return dict(FactListingSnapshot.objects.filter(date_id=key).exclude(est_diff_pct=None)
                .values_list("listing_id", "est_diff_pct"))


def build_day(day, engine=None):
    """Пересобрать витрины за дату из silver этой даты. Возвращает число строк по таблицам.

    Если silver за дату нет, прежние строки витрин остаются: нечем их заменить.
    """
    raw = lake.read_silver(day)
    if raw.empty:
        return {"snapshots": 0, "hex": 0, "district": 0}
    d = prepare(raw)
    key = date_key(day)
    d["est_diff_pct"] = d["property_id"].astype("int64").map(_estimates(key)).astype(float)
    opened = _local(d["published_at"]).fillna(_local(d["first_seen_at"]))
    d["days_on_market"] = (pd.Timestamp(day) - opened.dt.normalize()).dt.days.fillna(0).clip(lower=0).astype(int)
    clean = d[d["is_clean"]]
    hexes, districts = hex_prices(clean, engine), district_prices(clean, engine)

    names = dict(Property.SOURCES)
    with transaction.atomic():
        dim_date(day)
        DimSource.objects.bulk_create([DimSource(code=c, name=names.get(c, c)) for c in d["source"].unique()],
                                      ignore_conflicts=True)
        builders = [b for b in d["builder"].unique() if b]
        DimBuilder.objects.bulk_create([DimBuilder(name=b) for b in builders], ignore_conflicts=True)
        locations = _keys_of(DimLocation, d, _LOCATION)
        properties = _keys_of(DimProperty, d, _PROPERTY)
        sources = dict(DimSource.objects.values_list("code", "id"))

        for model in (FactListingSnapshot, FactHexPriceDaily, FactDistrictPriceDaily):
            model.objects.filter(date_id=key).delete()
        FactListingSnapshot.objects.bulk_create([
            FactListingSnapshot(
                listing_id=int(r.property_id), date_id=key, deal_type=r.deal_type,
                location_id=locations[tuple(getattr(r, c) for c in _LOCATION)],
                property_id=properties[tuple(getattr(r, c) for c in _PROPERTY)],
                source_id=sources[r.source], price_usd=r.price_usd, area=r.area, price_per_m2=r.price_per_m2,
                days_on_market=r.days_on_market, is_clean=r.is_clean,
                est_diff_pct=None if pd.isna(r.est_diff_pct) else r.est_diff_pct)
            for r in d.itertuples()], batch_size=2000)
        FactHexPriceDaily.objects.bulk_create(
            [FactHexPriceDaily(date_id=key, **r) for r in _records(hexes)], batch_size=2000)
        FactDistrictPriceDaily.objects.bulk_create(
            [FactDistrictPriceDaily(date_id=key, **r) for r in _records(districts)], batch_size=2000)
    return {"snapshots": len(d), "hex": len(hexes), "district": len(districts)}


def _snapshot_rows(**where):
    rows = FactListingSnapshot.objects.filter(**where).values_list(
        "listing_id", "date_id", "deal_type", "price_per_m2", "is_clean", "location__city", "location__district",
        "location__hex_r8", "property__property_type")
    return pd.DataFrame(list(rows), columns=["listing_id", "date_id", "deal_type", "price_per_m2", "is_clean", "city",
                                             "district", "hex_r8", "property_type"])


def _monthly_stats(rows, engine):
    """Каждая строка входит в город, район и соту r8, в группу своего типа и в группу all."""
    if rows.empty:
        return group_apply(rows, MONTHLY_KEYS, monthly_stats, MONTHLY_SCHEMA, engine)
    scopes = [("city", rows["city"]), ("district", rows["district"]), ("hex", rows["hex_r8"])]
    both = pd.concat([rows.assign(scope=scope, key=key)[key != ""] for scope, key in scopes], ignore_index=True)
    both = both[MONTHLY_KEYS + ["price_per_m2"]]
    both = pd.concat([both, both.assign(property_type="all")], ignore_index=True)
    return group_apply(both, MONTHLY_KEYS, monthly_stats, MONTHLY_SCHEMA, engine)


def _snapshot_basis(months, engine):
    """По снимкам: в каждом месяце последний снимок объявления, и только потом проверка чистоты.

    Если сначала отобрать чистые строки, объявление, позже признанное дубликатом, войдёт по старому снимку.
    """
    parts = []
    for month in months:
        rows = _snapshot_rows(date_id__gte=month * 100 + 1, date_id__lte=month * 100 + 31)
        last = rows.sort_values("date_id").drop_duplicates("listing_id", keep="last")
        parts.append(last[last["is_clean"]].assign(month=month))
    return _monthly_stats(pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(), engine)


def _published_basis(engine):
    """По датам публикации: чистые строки последнего снимка. Предварительный ряд: в нём только ещё активные."""
    last = FactListingSnapshot.objects.aggregate(m=Max("date_id"))["m"]
    if last is None:
        return _monthly_stats(pd.DataFrame(), engine)
    rows = _snapshot_rows(date_id=last, is_clean=True)
    published = dict(Property.objects.exclude(published_at=None).values_list("id", "published_at"))
    moments = _local(rows["listing_id"].map(published))
    rows = rows[moments.notna()].assign(month=(moments.dt.year * 100 + moments.dt.month).dropna().astype("int64"))
    return _monthly_stats(rows, engine)


def build_monthly(month=None, engine=None):
    """Пересчитать fact_monthly_price на обоих основаниях. Возвращает число записанных строк по основаниям.

    month (дата): заменить по снимкам только этот месяц. Новый снимок меняет лишь свой месяц, поэтому ежедневный
    шаг не пересчитывает всю историю; без month пересчитывается всё. Ряд по датам публикации всегда считается заново.
    """
    if month:
        months = [month.year * 100 + month.month]
    else:
        months = sorted({k // 100 for k in FactListingSnapshot.objects.values_list("date_id", flat=True).distinct()})
    frames = {"snapshot": _snapshot_basis(months, engine), "published": _published_basis(engine)}
    with transaction.atomic():
        old_snapshots = FactMonthlyPrice.objects.filter(basis="snapshot")
        if month:
            old_snapshots = old_snapshots.filter(month=date(month.year, month.month, 1))
        old_snapshots.delete()
        FactMonthlyPrice.objects.filter(basis="published").delete()
        for basis, frame in frames.items():
            FactMonthlyPrice.objects.bulk_create([
                FactMonthlyPrice(basis=basis, scope=r["scope"], key=r["key"], deal_type=r["deal_type"],
                                 property_type=r["property_type"], month=date(r["month"] // 100, r["month"] % 100, 1),
                                 count=r["count"], median_ppm2=r["median_ppm2"], p25=r["p25"], p75=r["p75"])
                for r in frame.to_dict("records")], batch_size=2000)
    return {basis: len(frame) for basis, frame in frames.items()}
