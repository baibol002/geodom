"""API витрин и качества (раздел 14 ТЗ). Hex, properties, forecast и models лежат в своих приложениях."""
from datetime import date

from django.conf import settings
from django.db.models import Count, Q
from django.urls import path
from rest_framework.decorators import api_view
from rest_framework.response import Response

from config.api import error
from realty.models import Property

from . import dashboards as dash
from . import marts, quality as quality_store
from .models import FactDistrictPriceDaily


def _share(part, whole):
    return round(100 * part / whole, 2) if whole else None


def _deal(request):
    deal = request.query_params.get("deal", "sale")
    return deal if deal in dict(Property.DEALS) else None


BAD_DEAL = ("bad_deal", "Параметр deal должен быть sale или rent")


@api_view(["GET"])
def summary(request):
    """Число объявлений, доли точности адреса, дубликатов и выбросов."""
    deal = _deal(request)
    if not deal:
        return error(*BAD_DEAL)
    active = Property.objects.filter(is_active=True, deal_type=deal)
    totals = active.aggregate(total=Count("id"), duplicates=Count("id", filter=Q(duplicate_of__isnull=False)),
                              outliers=Count("id", filter=Q(duplicate_of__isnull=True, is_outlier=True)),
                              suspects=Count("id", filter=Q(duplicate_of__isnull=True, geo_suspect=True)))
    unique = totals["total"] - totals["duplicates"]
    precision = dict(active.filter(duplicate_of__isnull=True).values_list("geo_precision").annotate(n=Count("id")))
    day = marts.latest_date()
    return Response({
        "deal": deal, "date": day.isoformat() if day else None, "count": totals["total"], "unique": unique,
        "precision_share": {code: _share(precision.get(code, 0), unique) for code, _ in Property.PRECISION},
        "duplicates_share": _share(totals["duplicates"], totals["total"]),
        "outliers_share": _share(totals["outliers"], unique), "geo_suspect_share": _share(totals["suspects"], unique),
    })


@api_view(["GET"])
def districts(request):
    """Рейтинг районов с медианами. Витрина разделена по сделке, типу и группам комнат; другие фильтры здесь не применимы."""
    params = request.query_params
    deal = _deal(request)
    if not deal:
        return error(*BAD_DEAL)
    ptype = params.get("ptype", "all")
    if ptype != "all" and ptype not in dict(Property.TYPES):
        return error("bad_ptype", "Параметр ptype должен быть all, apartment, house или commercial")
    rooms = [r.strip() for r in params.get("rooms", "all").split(",") if r.strip()]
    if not set(rooms) <= {"all", "1", "2", "3", "4+"}:
        return error("bad_rooms", "Параметр rooms: all, 1, 2, 3 или 4+ через запятую")
    day = marts.latest_date()
    if not day:
        return Response({"deal": deal, "date": None, "results": []})
    rows = FactDistrictPriceDaily.objects.filter(date_id=marts.date_key(day), deal_type=deal, property_type=ptype, rooms_group__in=rooms) \
        .exclude(district=settings.CITY_NAME).order_by("rooms_group", "-median_ppm2")

    def item(r):
        few = r.count < dash.MIN_SAMPLE
        return {"district": r.district, "rooms": r.rooms_group, "count": r.count, "few": few,
                **{name: None if few else getattr(r, name) for name in ("median_ppm2", "p25", "p75", "median_area", "median_price", "bargain_share")}}

    return Response({"deal": deal, "ptype": ptype, "date": day.isoformat(), "results": [item(r) for r in rows]})


@api_view(["GET"])
def materials(request):
    """Ряды материалов и корреляции с индексом жилья. period: число месяцев; deal задаёт ряд жилья."""
    period = request.query_params.get("period", "")
    if period and not (period.isdigit() and 0 < int(period) <= 240):
        return error("bad_period", "Параметр period: число месяцев от 1 до 240")
    deal = _deal(request)
    if not deal:
        return error(*BAD_DEAL)
    months = int(period) if period else None
    series = dash.material_months(months)
    housing_series = dash.monthly(deal, months=months)
    housing = {r["month"]: r["median_ppm2"] for r in housing_series["valid"]}
    payload = {}
    for code, part in series.items():
        ordered = sorted(part.items())
        first = ordered[0][1]
        payload[code] = {"name": dash.MATERIALS.get(code, (code,))[0], "unit": dash.MATERIALS.get(code, ("", ""))[1],
                         "points": [{"month": m.isoformat(), "price_kgs": v, "index": round(100 * v / first, 2)} for m, v in ordered]}
    return Response({"deal": deal, "series": payload, "housing_basis": housing_series["basis"],
                     "housing_preliminary": housing_series["preliminary"], "correlations": dash.correlations(series, housing),
                     "note": "Корреляция показывает связь, а не причину." if series else "Рядов материалов нет: warehouse/materials.csv пуст."})


@api_view(["GET"])
def quality(request):
    """Метрики качества и дрейфа за дату; без даты последние посчитанные."""
    raw = request.query_params.get("date")
    day = None
    if raw:
        try:
            day = date.fromisoformat(raw)
        except ValueError:
            return error("bad_date", "Параметр date в формате ГГГГ-ММ-ДД")
    metrics = quality_store.get_quality(day)
    if metrics is None:
        return error("not_found", "Метрик за эту дату нет", status=404)
    return Response(metrics)


urlpatterns = [
    path("analytics/summary/", summary),
    path("analytics/districts/", districts),
    path("analytics/materials/", materials),
    path("quality/", quality),
]
