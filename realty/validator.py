"""Единый валидатор всех площадок (раздел 8, пункт 5; FR-19). Парсер только приводит данные к RawListing."""
import re
from dataclasses import dataclass, field
from datetime import datetime

from django.conf import settings
from django.utils import timezone

from warehouse.models import FactMacro

from . import dedupe, geo, normalize, streets
from .models import Property

FALLBACK_USD_KGS = 87.5  # только если в хранилище нет ни одного курса
AREA_RANGE = (5, 10000)
PPM2_RANGE = {"sale": (80, 15000), "rent": (0.5, 150)}

_DEALS = {d for d, _ in Property.DEALS}
_TYPES = {t for t, _ in Property.TYPES}
_CONDITIONS = {c for c, _ in Property.CONDITIONS}
_MATERIALS = {m for m, _ in Property.MATERIALS}


@dataclass
class Decision:
    """status: accepted — поля готовы для Property; rejected — reason из RejectedListing.REASONS;
    review — точка спорит с найденным домом, нужно решение администратора."""

    status: str
    fields: dict = field(default_factory=dict)
    reason: str = ""
    detail: str = ""
    unknown_district: str = ""
    geocoder_point: tuple = None


def usd_rate(day):
    """Сом за доллар на дату: ближайшая прошлая дата, затем ближайшая будущая, запасное значение, если курсов нет."""
    rates = FactMacro.objects.filter(usd_kgs__isnull=False)
    rate = (rates.filter(date__date__lte=day).order_by("-date__date").values_list("usd_kgs", flat=True).first()
            or rates.order_by("date__date").values_list("usd_kgs", flat=True).first())
    return rate or FALLBACK_USD_KGS


def _coordinate(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number and number == number else None


def _int(value, low, high):
    number = normalize.parse_int(value) if not isinstance(value, int) else value
    return number if number is not None and low <= number <= high else None


def _published(value):
    if not value:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return moment if timezone.is_aware(moment) else timezone.make_aware(moment)


def _address_problem(address, street, house):
    text = str(address or "").strip()
    if not re.search(r"[^\W\d_]", text):
        return "no_address", "Адрес не указан"
    if not street:
        if normalize.only_area(text):
            return "no_address", f"Адрес состоит только из района или ориентира: {text}"
        return "unparsed_address", f"Не похоже на улицу в Бишкеке: {text}"
    if not street.startswith("мкр ") and not street.endswith(" мкр") and normalize.is_area_name(street):
        return "no_address", f"Адрес состоит только из района или ориентира: {street}"
    if not house:
        return "no_house_number", f"Улица без номера дома: {street}"
    return None


def validate(raw, day=None, rate=None, network=False, geocache=None):
    """Решение по объявлению RawListing.

    day — дата снимка, по ней берётся курс; rate — готовый курс, чтобы не читать его на каждую запись;
    network — можно ли обращаться к Nominatim, если координат нет (демо-записи не обращаются никогда);
    geocache — заранее загруженный словарь GeoCache.
    """
    if not raw.external_id or len(str(raw.external_id)) > 64 or raw.deal_type not in _DEALS \
            or raw.property_type not in _TYPES:
        return Decision("rejected", reason="bad_record", detail="Нет внешнего ID, сделки или типа недвижимости")

    text_all = f"{raw.address_raw or ''} {raw.district_raw or ''}"
    district = normalize.normalize_district(raw.district_raw, raw.address_raw, raw.description)
    landmark = normalize.find_landmark(text_all) if not district else None
    if landmark:
        district = landmark["district"]
    # Номер района house.kg не название: администратору нечего привязывать, район находится по соседям.
    is_name = raw.district_raw and not str(raw.district_raw).startswith("micro_district:")
    unknown = str(raw.district_raw)[:200] if is_name and not district and not landmark else ""

    def reject(reason, detail):
        return Decision("rejected", reason=reason, detail=detail[:300], unknown_district=unknown)

    if raw.daily_rent:
        return reject("bad_record", "Посуточная аренда: цена не за месяц")
    street, house = normalize.parse_address(raw.address_raw, raw.house_number_raw)
    street, house = street[:160], house[:30]
    problem = _address_problem(raw.address_raw, street, house)
    street_only = (problem is not None and problem[0] == "no_house_number" and settings.ACCEPT_STREET_LEVEL
                   and not street.startswith("мкр ") and not street.endswith(" мкр"))
    if problem and not street_only:
        return reject(*problem)

    price, area = normalize.parse_number(raw.price), normalize.parse_number(raw.area)
    if not price or not area or price <= 0 or area <= 0:
        return reject("no_price_area", "Нет цены или площади")
    if not AREA_RANGE[0] <= area <= AREA_RANGE[1]:
        return reject("area_range", f"Площадь {area:g} м² вне {AREA_RANGE[0]}-{AREA_RANGE[1]}")
    currency = normalize.parse_currency(raw.currency)
    if not currency:
        return reject("bad_currency", f"Неизвестная валюта: {raw.currency or 'не указана'}")
    if currency == "KGS" and rate is None:
        rate = usd_rate(day or timezone.localdate())
    price_usd = price if currency == "USD" else price / rate
    ppm2 = price_usd / area
    low, high = PPM2_RANGE[raw.deal_type]
    if not low <= ppm2 <= high:
        return reject("ppm2_range", f"Цена за м² {ppm2:.2f} USD вне {low}-{high}")

    # Порядок из раздела 8: карточка, проверка заглушек, затем геокодер; точка не придумывается.
    lat, lng = _coordinate(raw.lat), _coordinate(raw.lng)
    had_point = lat is not None and lng is not None
    if had_point:
        lat, lng = geo.fix_swapped(lat, lng)
        if not geo.in_city(lat, lng):
            return reject("outside_city", f"Точка {lat:.4f}, {lng:.4f} вне границ города")
        if geo.is_placeholder(lat, lng):
            lat, lng = None, None
    is_demo = raw.source == "demo"
    namespace = "demo|" if is_demo else ""
    point_from_card = lat is not None
    distance = None
    geocoder_point = None
    precision = "exact"
    if street_only:
        # Только улица: нужна точка продавца у этой самой улицы. Геокодер дом не ищет, центр улицы не берётся.
        if not point_from_card:
            return reject("no_house_number", f"Улица без номера дома и без точки на карте: {street}")
        gap = streets.distance_m(lat, lng, street, network=network and not is_demo)
        if gap is None:
            return reject("no_house_number", f"Улица без номера дома, на карте OpenStreetMap такой улицы нет: {street}")
        if gap > settings.GEO_STREET_MAX_DISTANCE_M:
            return reject("geo_mismatch", f"Точка в {gap:.0f} м от улицы {street} "
                                          f"(порог {settings.GEO_STREET_MAX_DISTANCE_M} м)")
        precision, source, distance = "street", "card", gap
    else:
        answer = geo.geocode(street, house, district, network=network and not is_demo and not point_from_card,
                             cache=geocache, namespace=namespace)
        found_house = answer if answer and answer["found"] and answer["precision"] == "exact" else None
        if point_from_card:
            if found_house:
                geocoder_point = (found_house["lat"], found_house["lng"])
                distance = round(geo.distance_m(lat, lng, *geocoder_point), 1)
            source = "card"
        elif found_house:
            lat, lng, source = found_house["lat"], found_house["lng"], "nominatim"
        elif had_point:
            return reject("placeholder_coords", "Координаты-заглушка, а дом геокодер не нашёл")
        else:
            return reject("unparsed_address", f"Координат нет, геокодер не нашёл дом: {street} {house}")

    allowed_year = _int(raw.year_built, 1900, timezone.localdate().year + 5)
    fields = {
        "source": raw.source, "external_id": str(raw.external_id), "url": str(raw.url or "")[:500],
        "title": str(raw.title or "")[:300], "description": str(raw.description or ""),
        "deal_type": raw.deal_type, "property_type": raw.property_type,
        "condition": raw.condition if raw.condition in _CONDITIONS else normalize.parse_condition(raw.condition),
        "material": raw.material if raw.material in _MATERIALS else normalize.parse_material(raw.material),
        "series": str(raw.series or "")[:60], "complex_name": str(raw.complex_name or "")[:120],
        "builder": str(raw.builder or "")[:120], "year_built": allowed_year,
        "price_usd": round(price_usd, 2), "price_original": round(price, 2), "currency": currency,
        "area": round(area, 2), "price_per_m2": round(ppm2, 2),
        "rooms": _int(raw.rooms, 0, 50), "floor": _int(raw.floor, -5, 150),
        "floors_total": _int(raw.floors_total, 1, 150),
        "city": settings.CITY_NAME, "district_raw": str(raw.district_raw or "")[:200], "district": district[:80],
        "address_raw": str(raw.address_raw or "")[:300], "street": street, "house_number": house,
        "address": f"{street} {house}".strip()[:300], "lat": lat, "lng": lng, "geo_precision": precision, "geo_source": source,
        "geo_distance_m": distance, "phone_hash": str(raw.phone_hash or "")[:64],
        "published_at": _published(raw.published_at),
        **geo.hex_cells(lat, lng),
    }
    fields["fingerprint"] = dedupe.fingerprint(fields)
    decision = Decision("accepted", fields=fields, unknown_district=unknown, geocoder_point=geocoder_point)
    if precision == "exact" and distance is not None and distance > settings.GEO_MAX_DISCREPANCY_M:
        decision.status, decision.reason = "review", "geo_mismatch"
        decision.detail = (f"Точка карточки в {distance:.0f} м от дома по геокодеру "
                           f"(порог {settings.GEO_MAX_DISCREPANCY_M} м)")
    return decision
