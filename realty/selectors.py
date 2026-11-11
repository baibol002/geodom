"""Общие выборки объявлений для карты, списка, чата и моделей."""
import re

from django.db.models import F, Q
from django.db.models.functions import Abs

from warehouse.models import FactListingSnapshot

from . import geo
from .models import Property
from .scrapers.base import _PHONE_IN_TEXT

_LOCAL_PHONE = re.compile(r"(?<!\d)\d{2,3}[-\s]\d{2}[-\s]\d{2}(?!\d)")  # городской номер без кода: 62-12-34
_PICTOGRAMS = re.compile("[🀀-🫿☀-➿⬀-⯿︀-️‍⃣]+ *")


def clean_qs():
    """Чистое объявление для расчётов: активное, не дубликат, не выброс, координаты не под подозрением."""
    return Property.objects.filter(is_active=True, duplicate_of__isnull=True, is_outlier=False, geo_suspect=False)


def _number(filters, name):
    try:
        return float(filters.get(name))
    except (TypeError, ValueError):
        return None


def _values(filters, name):
    """Значения через запятую или список (QueryDict отдаёт повторяющийся параметр через getlist)."""
    if hasattr(filters, "getlist"):
        raw = filters.getlist(name)
    else:
        value = filters.get(name)
        raw = value if isinstance(value, (list, tuple, set)) else [value]
    return [part.strip() for item in raw if item not in (None, "") for part in str(item).split(",") if part.strip()]


def base_qs(filters=None):
    """Активные объявления без дубликатов с общими фильтрами API и страниц (раздел 14, FR-02).

    Выбросы и geo_suspect здесь остаются: карта показывает их серыми. Для расчётов добавьте clean=1 в filters
    или начните с clean_qs(). Продажа и аренда не смешиваются: без deal берётся sale, deal=all отключает отбор.
    Неверные значения фильтров игнорируются. Параметры: deal, ptype, rooms (1,2,4+), price_min, price_max,
    area_min, area_max, floor_min, floor_max, not_first, not_last, condition, material, district, min_precision,
    bbox (юг,запад,север,восток), clean.
    """
    filters = filters if filters is not None else {}
    qs = clean_qs() if filters.get("clean") else Property.objects.filter(is_active=True, duplicate_of__isnull=True)

    deal = filters.get("deal") or "sale"
    if deal != "all":
        qs = qs.filter(deal_type=deal)
    for name, field in (("ptype", "property_type"), ("condition", "condition"), ("material", "material"),
                        ("district", "district")):
        values = _values(filters, name)
        if values:
            qs = qs.filter(**{f"{field}__in": values})

    rooms = Q()
    for value in _values(filters, "rooms"):
        if value.endswith("+") and value[:-1].isdigit():
            rooms |= Q(rooms__gte=int(value[:-1]))
        elif value.isdigit():
            rooms |= Q(rooms=int(value))
    if rooms:
        qs = qs.filter(rooms)

    for name, lookup in (("price_min", "price_usd__gte"), ("price_max", "price_usd__lte"),
                         ("area_min", "area__gte"), ("area_max", "area__lte"),
                         ("floor_min", "floor__gte"), ("floor_max", "floor__lte")):
        value = _number(filters, name)
        if value is not None:
            qs = qs.filter(**{lookup: value})
    if filters.get("not_first"):
        qs = qs.exclude(floor=1)
    if filters.get("not_last"):
        qs = qs.exclude(floor=F("floors_total"))

    if filters.get("min_precision") == "exact":
        qs = qs.filter(geo_precision="exact")
    elif filters.get("min_precision") == "street":
        qs = qs.filter(geo_precision__in=("exact", "street"))

    box = _values(filters, "bbox")
    if len(box) == 4:
        try:
            south, west, north, east = (float(v) for v in box)
        except ValueError:
            return qs
        qs = qs.filter(lat__gte=south, lat__lte=north, lng__gte=west, lng__lte=east)
    return qs


def similar_to(prop, limit=6):
    """Та же сделка и тип, та же или соседняя сота r8, площадь в пределах 20%: сначала ближайшие по площади."""
    if not prop.hex_r8:
        return clean_qs().none()
    return (clean_qs().filter(deal_type=prop.deal_type, property_type=prop.property_type,
                              hex_r8__in=list(geo.neighbors(prop.hex_r8)),
                              area__gte=prop.area * 0.8, area__lte=prop.area * 1.2)
            .exclude(pk=prop.pk).annotate(area_gap=Abs(F("area") - prop.area)).order_by("area_gap", "-pk")[:limit])


def price_history(pk):
    """Цена объявления по снимкам хранилища: [(дата, цена), ...] от старых к новым."""
    return list(FactListingSnapshot.objects.filter(listing_id=pk).order_by("date__date")
                .values_list("date__date", "price_usd"))


def seller_text(text):
    """Текст продавца для показа: телефоны скрыты, значки убраны.

    При сборе телефоны вычищаются, но старые записи могли их сохранить.
    """
    return _PICTOGRAMS.sub("", _LOCAL_PHONE.sub("[телефон]", _PHONE_IN_TEXT.sub("[телефон]", text or ""))).strip()
