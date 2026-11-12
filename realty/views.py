"""Карта, список и карточка объявления, ручной перенос точки, избранное."""
import csv
import io
import re
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import F
from django.http import HttpResponse, HttpResponseForbidden, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from config import access, charts

from . import geo, maps, market, selectors
from .models import Favorite, Property, SavedSearch

PER_PAGE = 50
CSV_LIMIT = 5000
SORTS = {"price": "price_usd", "ppm2": "price_per_m2", "date": "published_at", "value": "est_diff_pct"}
LIST_SORTS = [("-date", "Новые"), ("price", "Дешевле"), ("-price", "Дороже"), ("value", "Выгоднее оценки"), ("ppm2", "Дешевле за м²")]
FIRST_DIRECTION = {"price": "price", "ppm2": "ppm2", "date": "-date", "value": "value"}  # первый щелчок по заголовку
GEO_SOURCES = {"card": "координаты из карточки объявления", "nominatim": "точка найдена геокодером по адресу",
               "manual": "точку перенёс сотрудник вручную"}
DEFAULT_VIEW = "42.86000,74.60000,13"  # первое открытие: застроенная часть города на весь экран
_VIEW = re.compile(r"-?\d{1,3}\.\d{1,8},-?\d{1,3}\.\d{1,8},\d{1,2}")


def _common(filters):
    return {"f": filters, "choices": maps.choices(), "query": maps.to_query(filters)}


PRICE_ROOMS = [("", "Любые"), ("1", "1 комната"), ("2", "2 комнаты"), ("3", "3 комнаты"), ("4+", "4 и больше")]
PRICE_MIN_LISTINGS = 5


def _median(values):
    values = sorted(values)
    n = len(values)
    return (values[n // 2] + values[(n - 1) // 2]) / 2 if n else None


def district_prices(deal="sale", kind="apartment", rooms=""):
    """Типичная цена по районам (от 5 объявлений), от дешёвых к дорогим, и все цены выборки."""
    filters = {"deal": deal, "ptype": kind, "clean": "1"}
    if rooms and kind == "apartment":
        filters["rooms"] = rooms
    by_district = {}
    for district, price, ppm2 in selectors.base_qs(filters).exclude(district="").values_list("district", "price_usd", "price_per_m2"):
        by_district.setdefault(district, []).append((price, ppm2))
    step = 10 if deal == "rent" else 500  # типичная цена круглым числом: $94 500, а не $94 760
    rows = [{"name": name, "count": len(items), "price": round(_median(p for p, _ in items) / step) * step,
             "ppm2": _median(m for _, m in items if m)}
            for name, items in by_district.items() if len(items) >= PRICE_MIN_LISTINGS]
    rows.sort(key=lambda r: r["price"])
    top = max((r["price"] for r in rows), default=1)
    base = {"deal": deal, "ptype": kind}
    for i, r in enumerate(rows):
        r["width"] = round(100 * r["price"] / top)
        r["tone"] = round(120 * (1 - i / max(len(rows) - 1, 1)))  # от зелёного (дешевле) к красному
        r["url"] = reverse("listings") + "?" + maps.to_query({**base, "district": r["name"], **({"rooms": [rooms]} if filters.get("rooms") else {})})
        r["map_url"] = reverse("map") + "?" + maps.to_query({**base, "district": r["name"]})
    return rows, [p for items in by_district.values() for p, _ in items]


def home(request):
    """Главная: что это за сайт, куда нажать, где дешевле и что продаётся ниже рынка."""
    rows, every = district_prices()
    bargains = (selectors.base_qs({"deal": "sale", "clean": "1"}).filter(est_diff_pct__lte=-maps.BARGAIN_PCT)
                .prefetch_related("photos").order_by(F("published_at").desc(nulls_last=True))[:4])
    active = selectors.base_qs({"deal": "all"})
    return render(request, "realty/home.html", {
        "total": active.count(), "sale": active.filter(deal_type="sale").count(), "rent": active.filter(deal_type="rent").count(),
        "median": round(_median(every) / 500) * 500 if every else None, "cheap": rows[:3], "dear": rows[-3:][::-1],
        "bargains": bargains, "bargain_pct": maps.BARGAIN_PCT, "here": request.get_full_path(),
        "favorite_ids": set(Favorite.objects.filter(user=request.user).values_list("property_id", flat=True))
        if request.user.is_authenticated else set()})


def prices(request):
    """Цены по районам простым языком: сколько стоит типичная квартира в каждом районе и где дешевле."""
    deal = "rent" if request.GET.get("deal") == "rent" else "sale"
    kind = "house" if request.GET.get("kind") == "house" else "apartment"
    rooms = request.GET.get("rooms", "")
    rooms = rooms if rooms in {v for v, _ in PRICE_ROOMS} else ""
    rows, every = district_prices(deal, kind, rooms)
    city = tools_city = None
    try:
        from assistant import tools
        tools_city = tools.market_stats(deal=deal, property_type=kind, rooms=int(rooms[0]) if rooms else None)
    except Exception:  # noqa: BLE001 — прогноз здесь вспомогательный, без него страница работает
        tools_city = None
    if tools_city and tools_city.get("forecast"):
        now = tools_city.get("median_per_m2")
        later = next((f for f in tools_city["forecast"] if f["months"] == 6), tools_city["forecast"][-1])
        if now:
            city = {"months": later["months"], "change": round(100 * (later["per_m2"] / now - 1))}
    def link(**change):
        params = {"deal": deal, "kind": kind, "rooms": rooms, **change}
        return "?" + "&".join(f"{k}={v}" for k, v in params.items() if v and not (k == "kind" and v == "apartment"))
    return render(request, "realty/prices.html", {
        "rows": rows, "deal": deal, "kind": kind, "rooms": rooms, "median": _median(every), "count": len(every),
        "cheap": rows[:3], "dear": rows[-3:][::-1], "trend": city,
        "deal_links": [(link(deal="sale"), "Купить", deal == "sale"), (link(deal="rent"), "Снять", deal == "rent")],
        "kind_links": [(link(kind="apartment"), "Квартиры", kind == "apartment"), (link(kind="house", rooms=""), "Дома", kind == "house")],
        "room_links": [(link(rooms=v), label, rooms == v) for v, label in PRICE_ROOMS] if kind == "apartment" else [],
        "room_label": dict(PRICE_ROOMS).get(rooms, "").lower() if rooms else ""})


def map_page(request):
    data = maps.build(request.GET)
    view = request.GET.get("view", "")
    return render(request, "realty/map.html", {
        **_common(data["filters"]), "data": data, "modes": maps.MODES, "resolutions": maps.RESOLUTIONS,
        "view_value": view if _VIEW.fullmatch(view) else DEFAULT_VIEW, "here": request.get_full_path(),
        "without_district": maps.to_query({k: v for k, v in data["filters"].items() if k != "district"})})


def _listing_selection(query):
    """Отбор списка. Сота считается по чистому набору: иначе число строк разойдётся с числом во всплывающем окне."""
    filters = maps.clean_filters(query)
    hex_id = query.get("hex") or ""
    res = maps.hex_resolution(hex_id)
    if res is None:
        return filters, "", selectors.base_qs(filters)
    qs = selectors.base_qs({**filters, "clean": "1"}).filter(geo_precision__in=maps.MAPPABLE, **{f"hex_r{res}": hex_id})
    return filters, hex_id, qs


def _ordered(qs, sort):
    key = sort.lstrip("-")
    column = F(SORTS.get(key, "published_at"))
    order = column.desc(nulls_last=True) if sort.startswith("-") or key not in SORTS else column.asc(nulls_last=True)
    return qs.order_by(order, "-pk")


def _headers(base, sort, unit):
    current = sort.lstrip("-")
    rows = []
    for label, key, numeric in (("Адрес", None, False), ("Район", None, False), ("Комнаты", None, True),
                                ("Площадь, м²", None, True), ("Этаж", None, True), ("Цена, $", "price", True),
                                (f"Цена за м², {unit}", "ppm2", True), ("Отклонение от оценки", "value", True),
                                ("Источник", None, False), ("Опубликовано", "date", True)):
        row = {"label": label, "numeric": numeric, "on": key == current}
        if key:
            target = ("" if sort.startswith("-") else "-") + key if key == current else FIRST_DIRECTION[key]
            row["url"] = f"?{base}&sort={target}" if base else f"?sort={target}"
            row["arrow"] = ("↓" if sort.startswith("-") else "↑") if key == current else ""
        rows.append(row)
    return rows


def _decimal(value, digits=1):
    return "" if value is None else f"{value:.{digits}f}".replace(".", ",")


def _text_cell(value):
    # Текст приходит с чужих сайтов: Excel не должен принять его за формулу.
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


def _csv_response(qs):
    """Точка с запятой и десятичная запятая: так русский Excel сам раскладывает файл по столбцам."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Адрес", "Район", "Сделка", "Тип", "Комнаты", "Площадь, м²", "Этаж", "Этажей", "Цена, $",
                     "Цена за м², $", "Оценка модели за м², $", "Отклонение от оценки, %", "Точность адреса",
                     "Источник", "Дата публикации", "Ссылка на оригинал"])
    for p in qs[:CSV_LIMIT]:
        writer.writerow([_text_cell(p.address), _text_cell(p.district), p.get_deal_type_display(),
                         p.get_property_type_display(), p.rooms, _decimal(p.area), p.floor, p.floors_total,
                         round(p.price_usd), round(p.price_per_m2), _decimal(p.est_ppm2, 0), _decimal(p.est_diff_pct),
                         p.get_geo_precision_display(), p.get_source_display(),
                         p.published_at.date().isoformat() if p.published_at else "", p.url])
    response = HttpResponse(buffer.getvalue().encode("utf-8-sig"), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="geodom-listings.csv"'
    return response


def listings(request):
    filters, hex_id, qs = _listing_selection(request.GET)
    sort = request.GET.get("sort", "-date")
    if sort.lstrip("-") not in SORTS:
        sort = "-date"
    qs = _ordered(qs, sort)
    if request.GET.get("format") == "csv" and access.is_pro(request.user):
        return _csv_response(qs)
    base = maps.to_query(filters, hex=hex_id)
    page = Paginator(qs.prefetch_related("photos"), PER_PAGE).get_page(request.GET.get("page"))
    total = page.paginator.count
    favorite_ids = set()
    if request.user.is_authenticated:
        favorite_ids = set(Favorite.objects.filter(user=request.user, property__in=page.object_list).values_list("property_id", flat=True))
    return render(request, "realty/listings.html", {
        **_common(filters), "page": page, "total": total, "total_word": maps.listings_word(total), "sort": sort, "hex_id": hex_id,
        "sorts": [{"value": v, "label": label, "on": v == sort} for v, label in LIST_SORTS],
        "base_query": base, "paged": f"{base}&sort={sort}", "csv_url": f"?{base}&sort={sort}&format=csv",
        "districts": maps.districts(), "without_hex": maps.to_query(filters), "favorite_ids": favorite_ids,
        "bargain_pct": maps.BARGAIN_PCT,
        "here": request.get_full_path()})


def _spec(p):
    floor = None
    if p.floor is not None:
        floor = f"{p.floor} из {p.floors_total}" if p.floors_total else str(p.floor)
    district = None
    if p.district:
        district = p.district + (" (определён приближённо)" if p.district_approx else "")
    rows = [("Сделка", p.get_deal_type_display()), ("Тип", p.get_property_type_display()),
            ("Комнаты", p.rooms), ("Площадь", f"{charts.num(p.area, 1)} м²"), ("Этаж", floor),
            ("Ремонт", p.get_condition_display()), ("Материал", p.get_material_display()),
            ("Серия", p.series), ("Жилой комплекс", p.complex_name), ("Застройщик", p.builder),
            ("Год постройки", p.year_built), ("Город", p.city), ("Район", district or "не определён"),
            ("Адрес", p.address or p.address_raw or "не указан"),
            ("Снижений цены", p.price_drops or None), ("Источник", p.get_source_display()),
            ("Опубликовано", timezone.localtime(p.published_at).strftime("%d.%m.%Y") if p.published_at else None),
            ("Последний раз в выгрузке", timezone.localtime(p.last_seen_at).strftime("%d.%m.%Y") if p.last_seen_at else None)]
    return [(label, value) for label, value in rows if value not in (None, "")]


def _estimate(p):
    """Оценка модели на карточке; отметка рынка читается из est_diff_pct, модель здесь не вызывается."""
    if p.est_ppm2 is None:
        return None
    step = 10 if p.deal_type == "rent" else 100  # оценка — не точная цифра: $73 300, а не $73 306
    total = lambda ppm2: round(ppm2 * p.area / step) * step if ppm2 is not None else None
    out = {"ppm2": p.est_ppm2, "low": p.est_low, "high": p.est_high, "total": total(p.est_ppm2),
           "total_low": total(p.est_low), "total_high": total(p.est_high), "version": p.est_version,
           "mark": None, "tone": ""}
    if p.est_diff_pct is not None:
        size = round(abs(p.est_diff_pct))
        if size < 1:
            out["mark"] = "на уровне рынка"
        else:
            out["mark"] = f"{'дороже' if p.est_diff_pct > 0 else 'дешевле'} рынка на {size}%"
        if abs(p.est_diff_pct) >= maps.BARGAIN_PCT:  # мелкое отклонение цветом не выделяется: оно в пределах ошибки
            out["tone"] = "bad" if p.est_diff_pct > 0 else "good"
    return out


def _history(p):
    """График цены по снимкам, если их больше одного (FR-06)."""
    rows = selectors.price_history(p.pk)
    if len(rows) < 2:
        return None
    first, last = rows[0][1], rows[-1][1]
    since = rows[0][0].strftime("%d.%m.%Y")
    if last == first:
        title = f"Цена не менялась с {since}"
    else:
        change = abs(last - first)
        word = "выросла" if last > first else "снизилась"
        title = f"Цена {word} на ${charts.num(change)} ({charts.num(change / first * 100)}%) с {since}"
    # При коротком ряде подписи осей по месяцам повторялись бы, поэтому даты идут подписями.
    long_span = (rows[-1][0] - rows[0][0]).days >= 120
    x = [d if long_span else d.strftime("%d.%m.%y") for d, _ in rows]
    svg = charts.line([{"name": "Цена предложения", "x": x, "y": [v for _, v in rows]}], unit="$", height=240,
                      label="Цена объявления по снимкам")
    return {"title": title, "svg": svg, "asof": rows[-1][0], "columns": ["Дата снимка", "Цена, $"],
            "rows": [(d.strftime("%d.%m.%Y"), charts.num(v)) for d, v in rows]}


def _headline(p):
    """Заголовок объявления: «2-комн. квартира, 56 м², 5/18 этаж», как ищут люди."""
    kind = {"apartment": "квартира", "house": "дом", "commercial": "коммерческое помещение"}.get(p.property_type, "объект")
    parts = [f"{p.rooms}-комн. {kind}" if p.rooms else kind.capitalize(), f"{charts.num(p.area, 1)} м²"]
    if p.floor is not None:
        parts.append(f"{p.floor}/{p.floors_total} этаж" if p.floors_total else f"{p.floor} этаж")
    return ", ".join(parts)


def listing(request, pk):
    p = get_object_or_404(Property.objects.select_related("duplicate_of"), pk=pk)
    on_map = p.geo_precision in maps.MAPPABLE and p.lat is not None and p.lng is not None
    point = None
    if on_map:
        fill = maps.SUSPECT if p.geo_suspect or p.is_outlier else (maps.EXACT if p.geo_precision == "exact" else maps.STREET)
        point = [[p.lat, p.lng, fill, str(escape(p.address)), None, 7]]
    similar = list(selectors.similar_to(p))
    is_favorite = request.user.is_authenticated and Favorite.objects.filter(user=request.user, property=p).exists()
    return render(request, "realty/listing.html", {
        "p": p, "spec": _spec(p), "estimate": _estimate(p), "history": _history(p), "similar": similar,
        "bargain_pct": maps.BARGAIN_PCT, "here": request.get_full_path(),
        "favorite_ids": set(Favorite.objects.filter(user=request.user).values_list("property_id", flat=True))
        if request.user.is_authenticated else set(),
        "on_map": on_map, "point": point, "geo_source": GEO_SOURCES.get(p.geo_source, ""),
        "is_favorite": is_favorite, "description": selectors.seller_text(p.description),
        "position": market.market_position(p), "mortgage": market.mortgage(p.price_usd) if p.deal_type == "sale" else None,
        "in_compare": p.pk in market.compare_ids(request.session), "headline": _headline(p),
        "deal_listings": f"{reverse('listings')}?deal={p.deal_type}", "district_listings":
        f"{reverse('listings')}?{urlencode({'deal': p.deal_type, 'district': p.district})}" if p.district else "",
        "district_prices": f"{reverse('prices')}?deal={p.deal_type}" + (f"&rooms={min(p.rooms, 4)}" if p.rooms and p.property_type == "apartment" else ""),
        "title_text": selectors.seller_text(p.title), "unit": maps.ppm2_unit(p.deal_type),
        "original": p.url if p.url.startswith(("http://", "https://")) else "",
        "pick_lat": f"{p.lat:.6f}" if p.lat is not None else "", "pick_lng": f"{p.lng:.6f}" if p.lng is not None else "",
        "duplicates": list(p.duplicates.filter(is_active=True).only("pk", "address")[:10])})


def _float(value):
    try:
        return float(str(value).replace(",", "."))
    except ValueError:
        return None


@require_POST
def listing_move(request, pk):
    """FR-15: сотрудник переносит точку. Очистка потом сохраняет ручную точку (realty.cleaning._MANUAL_KEEPS)."""
    if not request.user.is_authenticated:
        return redirect(f"{reverse('login')}?next={reverse('listing', args=[pk])}")
    if not request.user.is_staff:
        return HttpResponseForbidden("Переносить точку может только сотрудник.")
    p = get_object_or_404(Property, pk=pk)
    lat, lng = _float(request.POST.get("lat", "")), _float(request.POST.get("lng", ""))
    if not geo.in_city(lat, lng):
        messages.error(request, "Точка не сохранена: координаты не указаны или лежат вне города.")
        return redirect("listing", pk=pk)
    for field, value in geo.hex_cells(lat, lng).items():
        setattr(p, field, value)
    p.lat, p.lng, p.geo_precision, p.geo_source = lat, lng, "exact", "manual"
    p.geo_suspect, p.geo_distance_m, p.geo_checked_at = False, None, timezone.now()
    p.save(update_fields=["lat", "lng", "hex_r7", "hex_r8", "hex_r9", "geo_precision", "geo_source", "geo_suspect",
                          "geo_distance_m", "geo_checked_at", "updated_at"])
    maps.invalidate()
    messages.success(request, "Точка перенесена: адрес теперь считается точным, источник координат указан как ручной.")
    return redirect("listing", pk=pk)


@login_required
def favorites(request):
    saved = Favorite.objects.filter(user=request.user).select_related("property").order_by("-created_at")
    return render(request, "realty/favorites.html", {
        "items": [f.property for f in saved], "searches": request.user.searches.order_by("-created_at")})


@login_required
@require_POST
def favorite_toggle(request, pk):
    p = get_object_or_404(Property, pk=pk)
    favorite, created = Favorite.objects.get_or_create(user=request.user, property=p)
    if not created:
        favorite.delete()
    back = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(back)
    return redirect("listing", pk=pk)


@login_required
@require_POST
def search_save(request):
    filters = maps.clean_filters(QueryDict(request.POST.get("query", "")[:1000]))
    name = request.POST.get("name", "").strip()[:120] or maps.describe(filters)
    SavedSearch.objects.create(user=request.user, name=name, query=maps.to_query(filters)[:500])
    messages.success(request, f"Поиск сохранён: {name}.")
    back = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(back)
    return redirect("favorites")


@login_required
@require_POST
def search_delete(request, pk):
    get_object_or_404(SavedSearch, pk=pk, user=request.user).delete()
    return redirect("favorites")


@require_POST
def compare_toggle(request, pk):
    """Добавить объявление в сравнение или убрать. Войти не нужно: список живёт в сессии."""
    get_object_or_404(Property, pk=pk)
    added, error = market.compare_toggle(request.session, pk)
    if error:
        messages.warning(request, error)
    back = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}):
        back = reverse("listing", args=[pk])
    return redirect(back)


def listing_compare(request):
    ids = market.compare_ids(request.session)
    found = {p.pk: p for p in Property.objects.filter(pk__in=ids).prefetch_related("photos")}
    props = [found[i] for i in ids if i in found]
    if len(props) != len(ids):  # объявление удалили — убираем из списка
        request.session[market.COMPARE_KEY] = [p.pk for p in props]
    return render(request, "realty/compare.html", {
        "props": props, "rows": market.compare_table(props) if props else [], "max": market.COMPARE_MAX,
        "mixed": len({p.deal_type for p in props}) > 1, "here": request.get_full_path()})
