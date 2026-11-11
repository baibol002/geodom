"""API объявлений и сот (раздел 14). Страницы неверные значения игнорируют, API отвечает ошибкой с кодом."""
from django.urls import path
from rest_framework.decorators import api_view
from rest_framework.response import Response

from config.api import error
from warehouse.models import FactMonthlyPrice

from . import maps, selectors
from .models import Property

DEFAULT_LIMIT, MAX_LIMIT = 1000, 5000
HEX_LISTINGS = 500
ROW = ("id", "deal_type", "property_type", "rooms", "area", "floor", "floors_total", "price_usd", "price_per_m2",
       "lat", "lng", "geo_precision", "geo_suspect", "is_outlier", "district", "address",
       "est_ppm2", "est_low", "est_high", "est_diff_pct")
CARD = ROW + ("title", "description", "condition", "material", "series", "complex_name", "builder", "year_built",
              "district_approx", "geo_source", "source", "url", "published_at", "first_seen_at", "last_seen_at",
              "price_drops", "is_active", "duplicate_of_id")


def _check(query):
    deal = query.get("deal")
    if deal and deal not in ("sale", "rent"):
        return error("bad_deal", "deal: допустимы sale или rent")
    for name in maps.NUMBERS:
        if query.get(name) not in (None, "") and not maps.is_number(query.get(name)):
            return error("bad_number", f"{name}: нужно число")
    box = query.get("bbox")
    if box and (len(box.split(",")) != 4 or not all(maps.is_number(v) for v in box.split(","))):
        return error("bad_bbox", "bbox: четыре числа через запятую: юг, запад, север, восток")
    return None


def _int(query, name, default):
    """Целое из запроса; None, если значение не целое."""
    raw = query.get(name)
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except ValueError:
        return None


def _row(values):
    # Район и нет адреса не дают точки: координаты таких записей наружу не отдаются (FR-04).
    if values["geo_precision"] not in maps.MAPPABLE:
        values.update(lat=None, lng=None)
    return values


@api_view(["GET"])
def properties(request):
    bad = _check(request.GET)
    if bad:
        return bad
    limit, cursor = _int(request.GET, "limit", DEFAULT_LIMIT), _int(request.GET, "cursor", 0)
    if limit is None or limit < 1:
        return error("bad_limit", f"limit: целое от 1 до {MAX_LIMIT}")
    if cursor is None or cursor < 0:
        return error("bad_cursor", "cursor: id последней полученной записи")
    limit = min(limit, MAX_LIMIT)
    filters = maps.clean_filters(request.GET)
    rows = list(selectors.base_qs(filters).filter(pk__gt=cursor).order_by("pk").values(*ROW)[:limit + 1])
    more = len(rows) > limit
    rows = rows[:limit]
    return Response({"results": [_row(r) for r in rows], "limit": limit,
                     "next_cursor": rows[-1]["id"] if more else None})


@api_view(["GET"])
def property_card(request, pk):
    card = Property.objects.filter(pk=pk).values(*CARD).first()
    if card is None:
        return error("not_found", "Объявление не найдено", 404)
    _row(card)
    card["description"] = selectors.seller_text(card["description"])
    card["title"] = selectors.seller_text(card["title"])
    prop = Property.objects.get(pk=pk)
    history = [{"date": d.isoformat(), "price_usd": price} for d, price in selectors.price_history(pk)]
    similar = [_row(r) for r in selectors.similar_to(prop).values(*ROW)]
    return Response({**card, "price_history": history, "similar": similar,
                     "estimate_note": "оценка модели, не гарантия цены"})


def _hex_metrics(row):
    n = int(row["n"])
    return {"hex_id": row["hex_id"], "count": n, "median_ppm2": round(row["median"], 1), "p25": round(row["p25"], 1),
            "p75": round(row["p75"], 1), "median_area": round(row["median_area"], 1),
            "mean_area": round(row["mean_area"], 1), "few": n < maps.FEW_BELOW}


def _hex_geojson(filters, res, min_count):
    frame = maps.hex_frame(filters, res)
    rows = frame[frame["n"] >= min_count].to_dict("records")
    return {"type": "FeatureCollection", "res": res, "deal": filters["deal"], "min_count": min_count,
            "features": [{"type": "Feature", "id": row["hex_id"], "geometry": maps.hex_geometry(row["hex_id"]),
                          "properties": _hex_metrics(row)} for row in rows]}


@api_view(["GET"])
def hex_collection(request):
    res = request.GET.get("res", "8")
    if res not in ("7", "8", "9"):
        return error("bad_res", "res: допустимы 7, 8 или 9")
    bad = _check(request.GET)
    if bad:
        return bad
    min_count = _int(request.GET, "min_count", maps.MIN_COUNT)
    if min_count is None or min_count < 0:
        return error("bad_min_count", "min_count: нужно целое число")
    min_count = max(min_count, maps.MIN_COUNT)  # раздел 8: сота из одного-двух объявлений не показывается
    filters = maps.clean_filters(request.GET)
    return Response(maps.cached(("api-hex", filters, res, min_count), lambda: _hex_geojson(filters, int(res), min_count)))


def _hex_card(filters, hex_id, res):
    frame = maps.hex_frame(filters, res, only=hex_id)
    metrics = _hex_metrics(frame.to_dict("records")[0]) if len(frame) else {"hex_id": hex_id, "count": 0, "few": True}
    ptype = filters.get("ptype", [])
    monthly = (FactMonthlyPrice.objects.filter(scope="hex", key=hex_id, deal_type=filters["deal"],
                                               property_type=ptype[0] if len(ptype) == 1 else "all")
               .order_by("month", "basis").values("month", "basis", "count", "median_ppm2", "p25", "p75"))
    field = f"hex_r{res}"
    listings = (selectors.base_qs({**filters, "clean": "1"}).filter(geo_precision__in=maps.MAPPABLE, **{field: hex_id})
                .order_by("-published_at", "-pk").values(*ROW)[:HEX_LISTINGS])
    return {"res": res, "deal": filters["deal"], "metrics": metrics,
            "monthly": [{**m, "month": m["month"].isoformat(), "preliminary": m["basis"] == "published"} for m in monthly],
            # Месячные ряды хранилище ведёт только для основного слоя r8.
            "monthly_note": "" if res == 8 else "Месячный ряд ведётся только для сот r8.",
            "listings": [_row(r) for r in listings]}


@api_view(["GET"])
def hex_detail(request, hex_id):
    res = maps.hex_resolution(hex_id)
    if res is None:
        return error("bad_hex", "hex_id: нужен идентификатор соты H3 разрешения 7, 8 или 9")
    bad = _check(request.GET)
    if bad:
        return bad
    filters = maps.clean_filters(request.GET)
    return Response(maps.cached(("api-hex-card", filters, hex_id), lambda: _hex_card(filters, hex_id, res)))


urlpatterns = [
    path("properties/", properties, name="api_properties"),
    path("properties/<int:pk>/", property_card, name="api_property"),
    path("analytics/hex/", hex_collection, name="api_hex"),
    path("analytics/hex/<str:hex_id>/", hex_detail, name="api_hex_detail"),
]
