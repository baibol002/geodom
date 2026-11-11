"""Улицы Бишкека из OpenStreetMap. По ним проверяется точка объявления, в котором указана только улица.

Сначала улица из объявления находится среди названий OSM (русских и кыргызских), затем считается расстояние
от точки продавца до ближайшего участка этой улицы. Центр улицы координатами не становится никогда.
"""
import json
import math
import re
import threading
from functools import lru_cache

import requests
from django.conf import settings
from rapidfuzz import fuzz

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
NAME_TAGS = ("name", "name:ru", "name:ky", "alt_name", "old_name", "old_name:ru")
TYPE_WORDS = {"улица", "ул", "проспект", "просп", "пр", "прт", "переулок", "пер", "бульвар", "бр", "тупик", "проезд",
              "шоссе", "площадь", "кольцо", "көчөсү", "кочосу", "проспекти", "проспектиси", "бульвары", "тар", "аллея",
              "микрорайон", "мкр", "г", "бишкек"}
ENDINGS = ("ского", "цкого", "ская", "цкая", "ской", "ский", "цкий", "ова", "ева", "ина", "ына", "ого", "ов", "ев", "ин",
           "ая", "ой", "ий", "а", "я")
MIN_STEM = 4
FUZZY_MIN_LEN, FUZZY_CUTOFF = 6, 90

_lock = threading.Lock()
_index = None


def _stem(token):
    for ending in ENDINGS:
        if token.endswith(ending) and len(token) - len(ending) >= MIN_STEM:
            return token[:-len(ending)]
    return token


def tokens(name):
    """Слова названия без типа улицы и окончаний: «Аалы Токомбаев проспекти» и «Токомбаева» дают общее «токомба»."""
    text = re.sub(r"[^\w\s]", " ", str(name or "").lower().replace("ё", "е").replace("-", " "))
    words = [w for w in text.split() if w and w not in TYPE_WORDS and not (len(w) == 1 and not w.isdigit())]
    return frozenset(_stem(w) for w in words)


def _path():
    return settings.DATA_DIR / "streets.json"


def download():
    """Один запрос к Overpass: все названные улицы в границах города с геометрией. Сохраняется в папку данных."""
    south, north, west, east = settings.BBOX
    query = f'[out:json][timeout:180];way["highway"]["name"]({south},{west},{north},{east});out tags geom;'
    response = requests.post(OVERPASS_URL, data={"data": query}, timeout=240, headers={"User-Agent": settings.PROJECT_UA})
    response.raise_for_status()
    return save(response.json().get("elements", []))


def save(ways):
    streets = {}
    for way in ways:
        line = [round(c, 5) for p in way.get("geometry") or [] for c in (p["lat"], p["lon"])]
        if len(line) < 4:
            continue
        for tag in NAME_TAGS:
            key = tokens((way.get("tags") or {}).get(tag))
            if key:
                streets.setdefault(" ".join(sorted(key)), []).append(line)
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(streets, ensure_ascii=False), encoding="utf-8")
    reset()
    return len(streets)


def reset():
    global _index
    _index = None
    _candidates.cache_clear()


def index(network=False):
    """{ключ из слов: [линии]}. Без файла и без разрешения на сеть — пусто: улицу тогда проверить нельзя."""
    global _index
    with _lock:
        if _index is None:
            path = _path()
            if not path.exists() and network:
                try:
                    download()
                except (requests.RequestException, ValueError):
                    return {}
            _index = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return _index


@lru_cache(maxsize=20_000)
def _candidates(street):
    wanted = tokens(street)
    if not wanted:
        return ()
    found = []
    for key, lines in (_index or {}).items():
        have = set(key.split())
        if wanted <= have or all(any(w == h or (len(w) >= FUZZY_MIN_LEN and fuzz.ratio(w, h) >= FUZZY_CUTOFF)
                                     for h in have) for w in wanted):
            found.extend(lines)
    return tuple(tuple(line) for line in found)


def _segment_m(lat, lng, a_lat, a_lng, b_lat, b_lng):
    kx = 111_320 * math.cos(math.radians(lat))
    ax, ay, bx, by = (a_lng - lng) * kx, (a_lat - lat) * 110_574, (b_lng - lng) * kx, (b_lat - lat) * 110_574
    dx, dy = bx - ax, by - ay
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / (dx * dx + dy * dy)))
    return math.hypot(ax + t * dx, ay + t * dy)


def distance_m(lat, lng, street, network=False):
    """Расстояние от точки до улицы в метрах. None — такой улицы в OSM не нашлось, проверить нельзя."""
    index(network)
    lines = _candidates(street)
    if not lines:
        return None
    best = math.inf
    for line in lines:
        for i in range(0, len(line) - 2, 2):
            best = min(best, _segment_m(lat, lng, line[i], line[i + 1], line[i + 2], line[i + 3]))
    return round(best, 1)
