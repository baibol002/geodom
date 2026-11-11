"""house.kg: страница списка содержит 20 полных записей в блоках self.__next_f, карточки открывать не нужно."""
import json
import re

from ..normalize import address_from_text, parse_complex, street_from_text
from .base import RawListing

BASE = "https://www.house.kg"
# Адреса разделов коммерции не подтверждены (дали 404), поэтому этот тип не собираем.
SECTIONS = {("sale", "apartment"): "kupit-kvartiru", ("rent", "apartment"): "snyat-kvartiru",
            ("sale", "house"): "kupit-dom", ("rent", "house"): "snyat-dom"}
CITY_PARAMS = {"region": 1, "town": 2}  # Бишкек

DEALS = {1: "sale", 2: "rent"}
TYPES = {1: "apartment", 2: "house"}
CURRENCIES = {1: "KGS", 2: "USD"}
CONDITIONS = {9: "pso", 3: "euro", 1: "good", 2: "average", 8: "unfinished"}
BUILDING_MATERIALS = {1: "brick", 2: "panel", 3: "monolith"}
HOUSE_MATERIALS = {1: "brick", 2: "panel", 3: "monolith", 5: "other", 6: "block", 7: "other", 8: "other",
                   9: "block", 10: "other"}
SERIES = {1: "102 серия", 2: "104 серия", 3: "104 серия улучшенная", 4: "105 серия", 5: "105 серия улучшенная",
          6: "106 серия", 7: "106 серия улучшенная", 8: "сталинка", 9: "хрущевка", 10: "индивидуальная планировка",
          11: "элитка", 12: "малосемейка", 13: "пентхаус", 14: "108 серия", 15: "107 серия", 16: "77 серия"}
DAILY_RENT_TERM = 2  # по сохранённым страницам: цена в сутки (3500 сом за 50 м² против 60 000 у срока 5)

_FLIGHT = re.compile(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)\s*</script>', re.S)
_RECORD_START = re.compile(r'\{"id":\d+,"region"')


def extract_records(html):
    """Достать записи объявлений из страницы списка."""
    text = []
    for chunk in _FLIGHT.findall(html):
        try:
            text.append(json.loads('"' + chunk + '"'))
        except ValueError:
            continue
    flight = "".join(text)
    decoder = json.JSONDecoder()
    records = {}
    for m in _RECORD_START.finditer(flight):
        try:
            record, _ = decoder.raw_decode(flight[m.start():])
        except ValueError:
            continue
        if isinstance(record, dict) and "house_number" in record:
            records[record["id"]] = record
    return list(records.values())


def iter_payloads(deal, ptype, max_pages, fetcher, first_page=1):
    section = SECTIONS[(deal, ptype)]
    seen = set()
    for page in range(first_page, first_page + max_pages):
        html = fetcher.get(f"{BASE}/{section}", params={**CITY_PARAMS, "page": page}).text
        fresh = [r for r in extract_records(html) if r["id"] not in seen]
        if not fresh:
            return
        for record in fresh:
            seen.add(record["id"])
            yield record


def parse(payload):
    """Запись house.kg -> RawListing. Цена берётся в валюте объявления: сом пересчитает валидатор по курсу на дату."""
    prices = {p.get("id"): p.get("price") for p in payload.get("prices") or []}
    currency = CURRENCIES.get(payload.get("currency_id"))
    if currency is None or prices.get(payload.get("currency_id")) is None:
        currency = "USD" if prices.get(2) is not None else "KGS" if prices.get(1) is not None else ""
    price = prices.get(2 if currency == "USD" else 1)

    ptype = TYPES.get(payload.get("category"), "")
    material = (HOUSE_MATERIALS.get(payload.get("material")) if ptype == "house"
                else BUILDING_MATERIALS.get(payload.get("building_type")))
    rooms, square = payload.get("rooms"), payload.get("square")
    kind = {"apartment": "квартира", "house": "дом"}.get(ptype, "объект")
    title = ", ".join(x for x in (f"{rooms}-комн. {kind}" if rooms else kind, f"{square} м²" if square else "") if x)
    slug = payload.get("slug") or ""
    micro = payload.get("micro_district")
    created = str(payload.get("created_at") or "").replace(" ", "T")
    description = payload.get("description") or ""
    return RawListing(
        source="house", external_id=str(payload["id"]), url=f"{BASE}/details/{slug}" if slug else "", title=title,
        description=description, deal_type=DEALS.get(payload.get("type_id"), ""), property_type=ptype,
        price=price, currency=currency, area=square, rooms=rooms, floor=payload.get("floor"),
        floors_total=payload.get("floors"), condition=CONDITIONS.get(payload.get("condition"), "unknown"),
        material=material or "unknown", series=SERIES.get(payload.get("serie"), ""),
        complex_name=parse_complex(description), year_built=payload.get("year"),
        # Подписей к номерам районов на странице нет: администратор привязывает номер к району алиасом.
        district_raw=f"micro_district:{micro}" if micro else "",
        address_raw=payload.get("address") or address_from_text(description) or street_from_text(description),
        house_number_raw=payload.get("house_number") or "",
        lat=payload.get("latitude"), lng=payload.get("longitude"), phone_hash=payload.get("phone_hash") or "",
        published_at=created, daily_rent=payload.get("rental_term") == DAILY_RENT_TERM)
