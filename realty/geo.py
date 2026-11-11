"""Геослой: границы города, соты H3, расстояния, заглушки, геокодер Nominatim с кэшем."""
import math
import re
import time

import h3
import requests
from django.conf import settings

from . import normalize
from .models import GeoCache

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_PAUSE_SEC = 1.1
PLACEHOLDER_RADIUS_M = 30
_last_call = 0.0


def in_city(lat, lng):
    if lat is None or lng is None:
        return False
    south, north, west, east = settings.BBOX
    return south <= lat <= north and west <= lng <= east


def fix_swapped(lat, lng):
    """Поменять широту и долготу местами, только если так точка оказывается в городе."""
    if lat is not None and lng is not None and not in_city(lat, lng) and in_city(lng, lat):
        return lng, lat
    return lat, lng


def hex_cells(lat, lng):
    return {f"hex_r{r}": h3.latlng_to_cell(lat, lng, r) for r in settings.HEX_RESOLUTIONS}


def cell_ring(cell):
    """Контур соты для GeoJSON: замкнутый список [долгота, широта]."""
    ring = [[lng, lat] for lat, lng in h3.cell_to_boundary(cell)]
    return ring + ring[:1]


def cell_center(cell):
    return h3.cell_to_latlng(cell)


def neighbors(cell, k=1):
    return h3.grid_disk(cell, k)


def grid_distance(a, b):
    """Число шагов между сотами; 999, если соты слишком далеко или значения пустые."""
    if not a or not b:
        return 999
    if a == b:
        return 0
    try:
        return h3.grid_distance(a, b)
    except Exception:
        return 999


def distance_m(lat1, lng1, lat2, lng2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(a))


_DISTRICT_CENTERS = [(d["lat"], d["lng"]) for d in normalize.DISTRICTS.values()]


def is_placeholder(lat, lng):
    """Точка совпадает с заглушкой сайта, центром города или центром района: это не координаты дома."""
    # Допуск в градусах грубо отсекает почти все точки до расчёта расстояния: так валидатор быстрее.
    dlat, dlng = PLACEHOLDER_RADIUS_M / 111000, PLACEHOLDER_RADIUS_M / 80000
    for p_lat, p_lng in list(settings.GEO_PLACEHOLDERS) + _DISTRICT_CENTERS:
        if abs(lat - p_lat) < dlat and abs(lng - p_lng) < dlng \
                and distance_m(lat, lng, p_lat, p_lng) <= PLACEHOLDER_RADIUS_M:
            return True
    return False


def geocode_query(street, house, district=""):
    return ", ".join(x for x in (street, house, district, settings.CITY_NAME) if x)


def _leading_number(house):
    m = re.match(r"\d+", str(house or ""))
    return m.group(0) if m else ""


def classify(item, house):
    """Уровень ответа Nominatim: exact только если в ответе именно этот номер дома, а не улица или соседний дом."""
    number = (item.get("address") or {}).get("house_number")
    if number and _leading_number(number) == _leading_number(house):
        return "exact"
    kind = item.get("addresstype") or item.get("type") or ""
    category = item.get("category") or item.get("class") or ""
    if number or kind in ("house", "building", "road", "street", "pedestrian", "residential") \
            or category in ("building", "highway"):
        return "street"
    return "none"


def _ask_nominatim(query, house):
    """Ответ сервиса; None, если сервис недоступен (такой ответ не кэшируется, запрос повторится позже)."""
    global _last_call
    wait = NOMINATIM_PAUSE_SEC - (time.monotonic() - _last_call)
    if wait > 0:
        time.sleep(wait)
    south, north, west, east = settings.BBOX
    params = {"q": query, "format": "jsonv2", "limit": 1, "addressdetails": 1, "countrycodes": "kg",
              "viewbox": f"{west},{north},{east},{south}", "bounded": 1}
    try:
        response = requests.get(NOMINATIM_URL, params=params, headers={"User-Agent": settings.PROJECT_UA}, timeout=15)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        return None
    finally:
        _last_call = time.monotonic()
    if data:
        lat, lng = float(data[0]["lat"]), float(data[0]["lon"])
        if in_city(lat, lng):
            return {"found": True, "lat": lat, "lng": lng, "precision": classify(data[0], house)}
    return {"found": False, "lat": None, "lng": None, "precision": "none"}


def geocode(street, house, district="", network=True, cache=None, namespace=""):
    """Найти дом: {"found", "lat", "lng", "precision"} или None, если ответа нет.

    network=False — только кэш. cache — заранее загруженный словарь GeoCache (ускоряет очистку),
    namespace отделяет вымышленные адреса демо от настоящих, чтобы они не попали к реальным данным.
    """
    # Район из нашего справочника OSM может не знать, и тогда Nominatim не находит дом: второй запрос без района.
    queries = [geocode_query(street, house, district)] + ([geocode_query(street, house)] if district else [])
    best = None
    for text in queries:
        query = namespace + text
        if cache is not None:
            hit = cache.get(query)
        else:
            hit = GeoCache.objects.filter(query=query).values("found", "lat", "lng", "precision").first()
        answer = {k: hit[k] for k in ("found", "lat", "lng", "precision")} if hit is not None else None
        if answer is None and network:
            answer = _ask_nominatim(text, house)
            if answer is not None:
                GeoCache.objects.update_or_create(query=query, defaults=answer)
                if cache is not None:
                    cache[query] = answer
        if answer is None:
            continue
        if answer["found"] and answer["precision"] == "exact":
            return answer
        best = best or answer
    return best
