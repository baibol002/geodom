"""Очистка за день: bronze -> парсер -> единый валидатор -> Property, журнал пропусков, очередь проверки, silver."""
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from warehouse import lake

from . import dedupe, normalize
from .models import District, GeoCache, ListingFix, Property, RejectedListing, ReviewItem
from .scrapers import base, house, lalafo
from .validator import Decision, usd_rate, validate

PARSERS = {"house": house.parse, "lalafo": lalafo.parse, "demo": base.parse_plain, "manual": base.parse_plain, "user": base.parse_plain}
INACTIVE_AFTER_DAYS = 3
NEIGHBOURS, NEIGHBOUR_KM = 3, 2.0
OUTLIER_GROUP_MIN = 12
OUTLIER_IQR_MULT = 2.5
PRICE_DROP_MIN_RATIO = 0.999
CHUNK = 500

SILVER_COLUMNS = ["property_id", "source", "external_id", "city", "deal_type", "property_type", "rooms", "floor",
                  "floors_total", "condition", "material", "builder", "complex_name", "price_usd", "area",
                  "price_per_m2", "district", "lat", "lng", "geo_precision", "hex_r7", "hex_r8", "hex_r9",
                  "is_outlier", "geo_suspect", "duplicate_of_id", "published_at", "first_seen_at", "carried"]
_MANUAL_KEEPS = {"lat", "lng", "hex_r7", "hex_r8", "hex_r9", "geo_precision", "geo_source", "geo_distance_m"}
_KEEP_IF_EMPTY = {"geo_distance_m"}  # другой шаг мог уже записать проверку, отсутствие нового значения её не отменяет
_DUPLICATE_FIELDS = {"price_usd", "area", "rooms", "floor", "floors_total", "lat", "lng", "phone_hash", "deal_type",
                     "property_type", "district"}


def noon(day):
    """Момент для поля времени по дате снимка: полдень, чтобы дата не менялась при переводе в UTC."""
    return timezone.make_aware(datetime.combine(day, time(12)))


def _chunks(items, size=CHUNK):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def review_key(source, external_id):
    return f"address:{source}:{external_id}"[:200]


def take_off_map(prop, distance=None):
    """Спорная точка не показывается: объявление снято, координаты убраны, данные остаются администратору."""
    prop.is_active = False
    prop.lat = prop.lng = None
    prop.hex_r7 = prop.hex_r8 = prop.hex_r9 = ""
    prop.geo_precision = "none"
    if distance is not None:
        prop.geo_distance_m = distance
    return prop


def _same_point(payload, fields):
    return (payload.get("address"), payload.get("card_lat"), payload.get("card_lng")) \
        == (fields["address"], fields["lat"], fields["lng"])


def _json_safe(fields):
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in fields.items() if k != "description"}


def _review_payload(raw, decision):
    point = decision.geocoder_point or (None, None)
    return {"source": raw.source, "external_id": str(raw.external_id), "url": raw.url, "address_raw": raw.address_raw,
            "address": decision.fields.get("address", ""), "card_lat": decision.fields.get("lat"),
            "card_lng": decision.fields.get("lng"), "geo_lat": point[0], "geo_lng": point[1],
            "distance_m": decision.fields.get("geo_distance_m"), "detail": decision.detail,
            "fields": _json_safe(decision.fields)}


def _apply_fix(raw, fix):
    """Адрес и точка администратора заменяют разобранные: дальше запись проходит обычную проверку."""
    raw.address_raw, raw.house_number_raw = fix.street, fix.house
    if fix.lat is not None:
        raw.lat, raw.lng = fix.lat, fix.lng


def _parse_all(source, day, records, rate, network, geocache, fixes):
    """Разобрать записи за день. Сеть возможна только здесь, поэтому этот шаг идёт вне транзакции."""
    parse = PARSERS[source]
    results = {}
    for record in records:
        external_id = str(record["external_id"])
        raw = base.RawListing(source=source, external_id=external_id)
        try:
            raw = parse(record["payload"])
            raw.source, raw.external_id = source, external_id  # источник и ID задаёт bronze, а не содержимое записи
            if external_id in fixes:
                _apply_fix(raw, fixes[external_id])
            decision = validate(raw, day=day, rate=rate, network=network, geocache=geocache)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            decision = Decision("rejected", reason="bad_record", detail=f"Запись не разобрана: {e!r}"[:300])
        results[external_id] = (raw, decision)
    return results


def _rejected_row(source, external_id, raw, decision, day):
    return RejectedListing(source=source, external_id=external_id[:64], url=str(raw.url or "")[:500],
                           reason=decision.reason, detail=decision.detail[:300],
                           address_raw=str(raw.address_raw or "")[:300],
                           lat=_float(raw.lat), lng=_float(raw.lng), seen_on=day)


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _upsert(source, accepted, day):
    """Шаг 1 дубликатов: источник + внешний ID. Вернуть {external_id: Property} и множество новых и изменённых."""
    stamp = noon(day)
    existing = {}
    for chunk in _chunks(accepted):
        for prop in Property.objects.filter(source=source, external_id__in=chunk):
            existing[prop.external_id] = prop

    new, changed, seen_only, dirty, touched = [], [], [], set(), set()
    now = timezone.now()
    for external_id, fields in accepted.items():
        checked = stamp if fields["geo_distance_m"] is not None or fields["geo_source"] == "nominatim" else None
        prop = existing.get(external_id)
        if fields.get("district"):
            fields = {**fields, "district_approx": False}
        elif prop is not None and prop.district_approx:
            fields = {k: v for k, v in fields.items() if k != "district"}  # район, найденный по соседям, сохраняется
        if prop is None:
            new.append(Property(**fields, last_seen_at=stamp, geo_checked_at=checked))
            continue
        # Пересборка старой даты не должна откатывать более свежие данные.
        if prop.last_seen_at and prop.last_seen_at > stamp:
            continue
        differs = recheck_duplicate = False
        # Цена сравнивается в валюте объявления: изменение курса снижением цены не считается.
        if (fields["currency"] == prop.currency and prop.price_original
                and fields["price_original"] < prop.price_original * PRICE_DROP_MIN_RATIO):
            prop.price_drops += 1
            touched.add("price_drops")
            differs = True
        for key, value in fields.items():
            if (prop.geo_source == "manual" and key in _MANUAL_KEEPS) or (key in _KEEP_IF_EMPTY and value is None):
                continue
            if getattr(prop, key) != value:
                setattr(prop, key, value)
                touched.add(key)
                differs = True
                recheck_duplicate = recheck_duplicate or key in _DUPLICATE_FIELDS
        if checked and prop.geo_checked_at is None:
            prop.geo_checked_at = checked
            touched.add("geo_checked_at")
            differs = True
        if not prop.is_active:
            prop.is_active = True
            touched.add("is_active")
            differs = recheck_duplicate = True
        if differs:
            prop.last_seen_at, prop.updated_at = stamp, now
            changed.append(prop)
        else:
            seen_only.append(prop.pk)
        if recheck_duplicate:
            dirty.add(prop.pk)

    if new:
        Property.objects.bulk_create(new, batch_size=200)
        for chunk in _chunks(p.pk for p in new):
            Property.objects.filter(pk__in=chunk).update(first_seen_at=stamp)
        for prop in new:
            prop.first_seen_at = stamp
            existing[prop.external_id] = prop
            dirty.add(prop.pk)
    if changed:
        Property.objects.bulk_update(changed, sorted(touched | {"last_seen_at", "updated_at"}), batch_size=100)
    for chunk in _chunks(seen_only):
        Property.objects.filter(pk__in=chunk).update(last_seen_at=stamp)
    return existing, dirty, len(new), len(changed)


def _mark_outliers():
    """Выбросы внутри группы «сделка, тип»: логарифм цены за м², квартили ± 2,5 размаха. Записи не удаляются."""
    groups = defaultdict(list)
    for row in Property.objects.filter(is_active=True).values_list("pk", "deal_type", "property_type",
                                                                   "price_per_m2", "is_outlier"):
        groups[(row[1], row[2])].append(row)
    to_true, to_false = [], []
    for rows in groups.values():
        low, high = None, None
        if len(rows) >= OUTLIER_GROUP_MIN:
            logs = np.log([r[3] for r in rows])
            q1, q3 = np.percentile(logs, [25, 75])
            low, high = q1 - OUTLIER_IQR_MULT * (q3 - q1), q3 + OUTLIER_IQR_MULT * (q3 - q1)
        for row in rows:
            value = np.log(row[3])
            flag = low is not None and (value < low or value > high)
            if flag != row[4]:
                (to_true if flag else to_false).append(row[0])
    for chunk in _chunks(to_true):
        Property.objects.filter(pk__in=chunk).update(is_outlier=True)
    for chunk in _chunks(to_false):
        Property.objects.filter(pk__in=chunk).update(is_outlier=False)


def _mark_geo_suspect():
    """В одной точке много объявлений с разными адресами: координаты не про дом. Раздел 8 ТЗ."""
    points = defaultdict(list)
    for pk, lat, lng, address, flag in Property.objects.filter(is_active=True, lat__isnull=False).values_list(
            "pk", "lat", "lng", "address", "geo_suspect"):
        points[(round(lat, 4), round(lng, 4))].append((pk, address, flag))
    to_true, to_false = [], []
    for rows in points.values():
        suspect = (len(rows) >= settings.GEO_SUSPECT_MIN_COUNT
                   and len({r[1] for r in rows}) >= settings.GEO_SUSPECT_MIN_ADDRESSES)
        for pk, _, flag in rows:
            if suspect != flag:
                (to_true if suspect else to_false).append(pk)
    for chunk in _chunks(to_true):
        Property.objects.filter(pk__in=chunk).update(geo_suspect=True)
    for chunk in _chunks(to_false):
        Property.objects.filter(pk__in=chunk).update(geo_suspect=False)


def _write_silver(day, processed, rows):
    frame = pd.DataFrame(rows, columns=SILVER_COLUMNS)
    for column in ("published_at", "first_seen_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True)
    for column in ("rooms", "floor", "floors_total", "duplicate_of_id"):
        frame[column] = frame[column].astype("Int64")
    earlier = lake.read_silver(day)
    if not earlier.empty:
        earlier = earlier[~earlier["source"].isin(processed)]
        if not earlier.empty:
            frame = pd.concat([earlier, frame], ignore_index=True) if len(frame) else earlier
    return lake.write_silver(day, frame)


def snapshot_active(day):
    """Снимок базы за день: все активные объявления. Сайты могли не собираться, но объявления остаются в базе.

    carried — объявление не менялось в этот день: показатели приёма считают только новые записи.
    """
    columns = [c for c in SILVER_COLUMNS if c not in ("property_id", "carried")]
    stamp = noon(day)
    rows = []
    for row in Property.objects.filter(is_active=True).values("pk", "last_seen_at", *columns):
        seen = row.pop("last_seen_at")
        rows.append({**row, "property_id": row.pop("pk"), "carried": seen is None or seen.date() != stamp.date()})
    frame = pd.DataFrame(rows, columns=SILVER_COLUMNS)
    for column in ("published_at", "first_seen_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True)
    for column in ("rooms", "floor", "floors_total", "duplicate_of_id"):
        frame[column] = frame[column].astype("Int64")
    frame["carried"] = frame["carried"].astype(bool)
    return lake.write_silver(day, frame)


def _infer_districts():
    """Район по соседям, когда его нет в тексте объявления.

    house.kg отдаёт район номером без подписи, а центры районов в справочнике примерные. Проверка на реальной
    выборке, на объявлениях с районом в тексте: ближайший центр угадал 26%, три ближайших соседа 82%.
    Найденный так район помечается district_approx и сам не служит примером для других.
    """
    rows = list(Property.objects.filter(is_active=True, lat__isnull=False)
                .values("pk", "district", "district_approx", "lat", "lng"))
    known = [r for r in rows if r["district"] and not r["district_approx"]]
    todo = [r for r in rows if not r["district"] or r["district_approx"]]
    if not known or not todo:
        return
    scale = np.array([111.0, 111.0 * np.cos(np.radians(settings.CITY_CENTER[0]))])
    tree = cKDTree(np.array([[r["lat"], r["lng"]] for r in known]) * scale)
    k = min(NEIGHBOURS, len(known))
    _, found = tree.query(np.array([[r["lat"], r["lng"]] for r in todo]) * scale, k=k,
                          distance_upper_bound=NEIGHBOUR_KM)
    found = found.reshape(len(todo), k)
    updates = []
    for row, neighbours in zip(todo, found):
        names = [known[i]["district"] for i in neighbours if i < len(known)]
        name = Counter(names).most_common(1)[0][0] if names else ""
        if name != row["district"] or row["district_approx"] != bool(name):
            updates.append(Property(pk=row["pk"], district=name, district_approx=bool(name)))
    Property.objects.bulk_update(updates, ["district", "district_approx"], batch_size=200)


def clean_day(day, sources=None, network=None, only=None):
    """Обработать bronze за дату. Повторный запуск за ту же дату даёт тот же результат.

    sources — список источников, по умолчанию все, у которых есть bronze за эту дату.
    network — разрешить Nominatim для объявлений без координат; по умолчанию да (демо не обращается никогда).
    Возвращает сводку: bronze, accepted, new, updated, rejected, review, reasons, duplicate_links, disputed,
    deactivated, outliers, geo_suspect, silver_rows.
    """
    if District.objects.exists():
        normalize.reload_dictionaries()
    else:
        normalize.load_dictionaries()
    sources = list(sources) if sources else [code for code, _ in Property.SOURCES]
    network = True if network is None else network
    rate = usd_rate(day)
    geocache = {row["query"]: row for row in GeoCache.objects.values("query", "found", "lat", "lng", "precision")}
    disputes = {row["key"]: row for row in ReviewItem.objects.filter(kind="address").values("key", "status", "payload")}

    fixes = {}
    for fix in ListingFix.objects.all():
        fixes.setdefault(fix.source, {})[fix.external_id] = fix

    parsed = {}
    summary = Counter()
    for source in sources:
        records = lake.read_bronze(source, day)
        if only is not None:
            records = [r for r in records if str(r["external_id"]) in only]
        if records:
            summary["bronze"] += len(records)
            parsed[source] = _parse_all(source, day, records, rate, network, geocache, fixes.get(source, {}))

    reasons = Counter()
    silver_rows, dirty = [], set()
    with transaction.atomic():
        for source, results in parsed.items():
            journal = RejectedListing.objects.filter(source=source, seen_on=day)
            (journal if only is None else journal.filter(external_id__in=only)).delete()
            accepted, rejected, reviews, unknown = {}, [], [], {}
            manual = set(Property.objects.filter(source=source, geo_source="manual")
                         .values_list("external_id", flat=True))
            for external_id, (raw, decision) in results.items():
                if decision.unknown_district:
                    unknown.setdefault(normalize.norm_text(decision.unknown_district), (raw, decision.unknown_district))
                dispute = disputes.get(review_key(source, external_id))
                # Решение администратора сильнее автоматической проверки: он подтвердил точку или поставил её вручную.
                # Точку, которую администратор сам поставил на карте, геокодер не оспаривает.
                fix = fixes.get(source, {}).get(external_id)
                by_admin = source in ("manual", "user") or (fix is not None and fix.lat is not None)
                if decision.status == "review" and (by_admin or external_id in manual
                                                     or (dispute and dispute["status"] == "confirmed")):
                    decision.status = "accepted"
                # geocheck спрашивает геокодер с районом, найденным по соседям, а валидатор без него и может не найти
                # ответ в кэше. Спор остаётся в силе, пока администратор не решит или продавец не изменит точку.
                elif (decision.status == "accepted" and not by_admin and external_id not in manual and dispute
                      and dispute["status"] != "confirmed" and _same_point(dispute["payload"], decision.fields)):
                    decision.status, decision.reason = "review", "geo_mismatch"
                    decision.detail = dispute["payload"].get("detail", "")
                if decision.status == "accepted":
                    accepted[external_id] = decision.fields
                else:
                    reasons[decision.reason] += 1
                    rejected.append(_rejected_row(source, external_id, raw, decision, day))
                    if decision.status == "review":
                        reviews.append((external_id, raw, decision))

            props, new_dirty, new_count, changed_count = _upsert(source, accepted, day)
            dirty |= new_dirty
            summary.update(accepted=len(accepted), new=new_count, updated=changed_count)

            review_ids = [external_id for external_id, _, _ in reviews]
            current = {}
            for chunk in _chunks(review_ids):
                for prop in Property.objects.filter(source=source, external_id__in=chunk):
                    current[prop.external_id] = prop
            off_map = [take_off_map(current[external_id], decision.fields.get("geo_distance_m"))
                       for external_id, _, decision in reviews
                       if external_id in current and current[external_id].is_active]
            if off_map:
                Property.objects.bulk_update(off_map, ["is_active", "lat", "lng", "hex_r7", "hex_r8", "hex_r9",
                                                       "geo_precision", "geo_distance_m"], batch_size=200)
            ReviewItem.objects.bulk_create(
                [ReviewItem(kind="address", key=review_key(source, external_id), property=current.get(external_id),
                            payload=_review_payload(raw, decision)) for external_id, raw, decision in reviews],
                ignore_conflicts=True, batch_size=200)
            ReviewItem.objects.bulk_create(
                [ReviewItem(kind="district", key=f"district:{name}"[:200],
                            payload={"raw": label, "source": source, "external_id": str(raw.external_id),
                                     "address": raw.address_raw})
                 for name, (raw, label) in unknown.items()], ignore_conflicts=True, batch_size=200)
            RejectedListing.objects.bulk_create(rejected, batch_size=200)
            summary.update(rejected=len(rejected), review=len(reviews))

            # Источник без bronze за день (сбой сбора) не теряет объявления: снимаем только там, где сбор был.
            cutoff = noon(day - timedelta(days=INACTIVE_AFTER_DAYS))
            if source not in ("manual", "user") and only is None:  # внесённое вручную снимает только автор или администратор
                summary["deactivated"] += Property.objects.filter(
                    source=source, is_active=True, last_seen_at__lt=cutoff).update(is_active=False)

            for external_id, fields in accepted.items():
                prop = props[external_id]
                row = {column: fields.get(column) for column in SILVER_COLUMNS}
                row["property_id"], row["carried"] = prop.pk, False
                if prop.geo_source == "manual":
                    row.update(lat=prop.lat, lng=prop.lng, hex_r7=prop.hex_r7, hex_r8=prop.hex_r8, hex_r9=prop.hex_r9)
                silver_rows.append(row)

        if parsed:
            links = dedupe.run(dirty)
            summary.update(links)
            _mark_outliers()
            _mark_geo_suspect()
            _infer_districts()

        flags = {}
        for chunk in _chunks(row["property_id"] for row in silver_rows):
            for pk, *values in Property.objects.filter(pk__in=chunk).values_list(
                    "pk", "is_outlier", "geo_suspect", "duplicate_of_id", "first_seen_at", "district"):
                flags[pk] = values
        for row in silver_rows:
            outlier, suspect, duplicate_of, first_seen, district = flags[row["property_id"]]
            row.update(is_outlier=outlier, geo_suspect=suspect, duplicate_of_id=duplicate_of, first_seen_at=first_seen,
                       district=district)
            summary["outliers"] += outlier
            summary["geo_suspect"] += suspect
    if parsed and only is None:
        summary["silver_rows"] = _write_silver(day, list(parsed), silver_rows)
    return {**{k: summary[k] for k in ("bronze", "accepted", "new", "updated", "rejected", "review", "duplicate_links",
                                       "disputed", "deactivated", "outliers", "geo_suspect", "silver_rows")},
            "reasons": dict(reasons)}
