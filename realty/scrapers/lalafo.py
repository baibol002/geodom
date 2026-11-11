"""lalafo.kg: лента JSON. Адрес лежит только в тексте описания, а координаты часто заглушка: это решает валидатор."""
import re
from datetime import datetime, timezone

from ..normalize import address_from_text, parse_complex, parse_condition, parse_material, parse_number, street_from_text
from .base import RawListing

FEED = "https://lalafo.kg/api/search/v3/feed/search"
HEADERS = {"device": "pc", "country-id": "12", "language": "ru_RU", "Accept": "application/json"}
CITY_ID = 103184  # Бишкек
# Проверена только продажа квартир. Остальные подкатегории смешивают посуточную аренду и гостиницы.
SECTIONS = {("sale", "apartment"): 2046}
CATEGORIES = {category: key for key, category in SECTIONS.items()}

_AREA = re.compile(r"(\d+(?:[.,]\d+)?)\s*м\s*[²2]", re.I)
_ROOMS = re.compile(r"(\d+)\s*[- ]?\s*комн", re.I)
_FLOOR_OF = re.compile(r"(\d{1,2})\s*(?:этаж\w*)?\s*(?:из|/)\s*(\d{1,2})\s*(?:этаж|эт\b)", re.I)
_FLOOR = re.compile(r"(\d{1,2})\s*этаж", re.I)
_SERIES = re.compile(r"(элитка|индивидуалка|хрущ[её]вка|сталинка|малосемейка|\d{2,3}\s*серия)", re.I)


def iter_payloads(deal, ptype, max_pages, fetcher, first_page=1):
    category = SECTIONS[(deal, ptype)]
    seen = set()
    for page in range(first_page, first_page + max_pages):
        params = {"expand": "url", "per-page": 20, "category_id": category, "city_id": CITY_ID, "page": page}
        items = fetcher.get(FEED, params=params, headers=HEADERS).json().get("items") or []
        fresh = [i for i in items if i.get("id") not in seen]
        if not fresh:
            return
        for item in fresh:
            seen.add(item.get("id"))
            yield item


def _param(payload, name):
    for p in payload.get("params") or []:
        if p.get("name") == name:
            return str(p.get("value") or "")
    return ""


def parse(payload):
    """Запись lalafo -> RawListing. Категории вне SECTIONS получают пустую сделку, и валидатор их отклоняет."""
    title = payload.get("title") or ""
    description = payload.get("description") or ""
    text = f"{title}\n{description}"
    deal, ptype = CATEGORIES.get(payload.get("category_id"), ("", ""))
    area = _AREA.search(title) or _AREA.search(description)
    rooms = _ROOMS.search(title) or _ROOMS.search(description)
    floors = _FLOOR_OF.search(text)
    floor = floors or _FLOOR.search(title)
    series = _SERIES.search(title)
    url = payload.get("url") or ""
    created = payload.get("created_time")
    return RawListing(
        source="lalafo", external_id=str(payload["id"]), url=f"https://lalafo.kg{url}" if url.startswith("/") else url,
        title=title, description=description, deal_type=deal, property_type=ptype, price=payload.get("price"),
        currency=payload.get("currency") or "", area=parse_number(area.group(1)) if area else None,
        rooms=int(rooms.group(1)) if rooms else None, floor=int(floor.group(1)) if floor else None,
        floors_total=int(floors.group(2)) if floors else None, condition=parse_condition(title),
        material=parse_material(text), series=series.group(1).lower() if series else "",
        complex_name=parse_complex(text), district_raw=_param(payload, "Район Бишкека"),
        address_raw=payload.get("address") or address_from_text(description) or street_from_text(text), lat=payload.get("lat"),
        lng=payload.get("lng"), phone_hash=payload.get("phone_hash") or "",
        published_at=datetime.fromtimestamp(created, timezone.utc).isoformat() if created else "")
