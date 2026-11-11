"""Подложка карты через наш сервер.

CARTO перестал отдавать тайлы без ключа (на карте появлялись плашки «API KEY REQUIRED»),
а прямые запросы браузера к чужому домену режут блокаторы. Поэтому браузер запрашивает
/tiles/{z}/{x}/{y}.png, а сервер один раз скачивает тайл, кладёт на диск и дальше отдаёт сам.
Запросы ограничены областью Бишкека, чтобы прокси нельзя было использовать для чего-то другого.
"""
import math
import os
import threading
import time

import requests
from django.conf import settings
from django.http import Http404, HttpResponse

# 1x1 прозрачный PNG: тайл, который не удалось скачать, не должен ломать карту
BLANK = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)
MIN_ZOOM, MAX_ZOOM = 9, 19
_upstream = threading.BoundedSemaphore(2)  # политика OSM: не более двух соединений
_session = requests.Session()
_session.headers["User-Agent"] = settings.PROJECT_UA


def _tile_range(z):
    south, north, west, east = settings.BBOX
    margin = 0.15
    n = 2 ** z

    def col(lng):
        return int((lng + 180) / 360 * n)

    def row(lat):
        rad = math.radians(lat)
        return int((1 - math.log(math.tan(rad) + 1 / math.cos(rad)) / math.pi) / 2 * n)

    return (col(west - margin), col(east + margin), row(north + margin), row(south - margin))


def _respond(data, max_age):
    response = HttpResponse(data, content_type="image/png")
    response["Cache-Control"] = f"public, max-age={max_age}"
    return response


def tile(request, z, x, y):
    if not MIN_ZOOM <= z <= MAX_ZOOM:
        raise Http404
    x0, x1, y0, y1 = _tile_range(z)
    if not (x0 <= x <= x1 and y0 <= y <= y1):
        return _respond(BLANK, 86400)

    path = settings.TILE_DIR / str(z) / str(x) / f"{y}.png"
    fresh = path.exists() and time.time() - path.stat().st_mtime < settings.TILE_MAX_AGE_DAYS * 86400
    if fresh:
        return _respond(path.read_bytes(), 7 * 86400)

    try:
        with _upstream:
            r = _session.get(settings.TILE_UPSTREAM.format(z=z, x=x, y=y), timeout=15)
        r.raise_for_status()
    except requests.RequestException:
        if path.exists():
            return _respond(path.read_bytes(), 3600)
        return _respond(BLANK, 60)

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_bytes(r.content)
    os.replace(tmp, path)
    return _respond(r.content, 7 * 86400)
