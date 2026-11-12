from collections import Counter

from django.contrib import messages
from django.contrib.auth.decorators import user_passes_test
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from realty import normalize
from realty.models import District, Property, ReviewItem

from . import dashboards, reports as report_data
from .dashboards import Table, csv_response


def _attach_csv(request, tables):
    params = {k: v for k, v in request.GET.lists() if k not in ("format", "table")}
    base = urlencode(params, doseq=True)
    for t in tables:
        t.csv_url = "?" + (base + "&" if base else "") + "format=csv&table=" + t.key
    return "?" + (base + "&" if base else "") + "format=csv"


def _screen(name, template, build, show_date=True, show_period=True):
    def view(request):
        f = dashboards.parse(request.GET, show_date, show_period)
        data = build(f) if f.key else {"tables": []}
        if request.GET.get("format") == "csv":
            return csv_response(data["tables"], name, request.GET.get("table"))
        all_csv = _attach_csv(request, data["tables"])
        return render(request, template, {"f": f, "asof": f.day, "tabs": dashboards.TABS, "tab": name, "all_csv": all_csv,
                                          "has_tables": bool(data["tables"]), **data})
    view.__name__ = name
    return view


market = _screen("market", "warehouse/market.html", dashboards.market)
market_districts = _screen("market_districts", "warehouse/districts.html", dashboards.districts, show_period=False)
market_premiums = _screen("market_premiums", "warehouse/premiums.html", dashboards.premiums, show_period=False)
market_dynamics = _screen("market_dynamics", "warehouse/dynamics.html", dashboards.dynamics, show_date=False)
market_construction = _screen("market_construction", "warehouse/construction.html", dashboards.construction, show_date=False)
market_compare = _screen("market_compare", "warehouse/compare.html", dashboards.compare, show_period=False)


def quality(request):
    data = dashboards.quality(request.GET)
    if request.GET.get("format") == "csv":
        return csv_response(data["tables"], "quality", request.GET.get("table"))
    all_csv = _attach_csv(request, data["tables"])
    return render(request, "warehouse/quality.html", {**data, "all_csv": all_csv, "asof": data.get("day")})


def reports(request):
    return render(request, "warehouse/reports.html", {"reports": report_data.visible_reports(request.user)})


def report(request, slug):
    build = report_data.BUILDERS.get(slug)
    if not build or slug not in {r[0] for r in report_data.visible_reports(request.user)}:
        raise Http404("Такого отчёта нет")
    data = build()
    tables = data.get("tables", [])
    if request.GET.get("format") == "csv" and tables:
        return csv_response(tables, f"report-{slug}", request.GET.get("table"))
    all_csv = _attach_csv(request, tables)
    title = dict((s, t) for s, t, _ in report_data.REPORTS)[slug]
    return render(request, f"warehouse/report_{slug}.html", {**data, "all_csv": all_csv, "slug": slug, "report_title": title,
                                                             "reports": report_data.visible_reports(request.user)})


# --- очередь проверки: одна из двух страниц приложения, которая читает Property (раздел 13 это разрешает)

QUEUE_PAGE = {"duplicate": 15, "district": 25, "address": 6}
staff_only = user_passes_test(lambda u: u.is_active and u.is_staff)


def _decide(item, status, user):
    item.status = status
    item.decided_by = user
    item.decided_at = timezone.now()
    item.save(update_fields=["status", "decided_by", "decided_at"])


def _decide_duplicate(item, action, user):
    if action == "confirm":
        later, earlier = item.property, item.other
        if not later or not earlier:
            raise ValueError("Одной из записей пары уже нет.")
        root = earlier.duplicate_of or earlier
        # Цепочек не держим: всё, что ссылалось на более позднюю запись, переходит к оригиналу.
        if root.pk != later.pk:
            Property.objects.filter(duplicate_of=later).update(duplicate_of=root)
            later.duplicate_of = root
            later.save(update_fields=["duplicate_of"])
        _decide(item, "confirmed", user)
        return "Пара отмечена как дубликат. Витрины учтут это при следующей сборке."
    _decide(item, "rejected", user)
    return "Пара сохранена как разные объекты и больше не появится в очереди."


def _decide_district(item, action, post, user):
    if action != "confirm":
        _decide(item, "rejected", user)
        return "Отмечено: это не район."
    raw = item.payload.get("raw", "")
    alias = normalize.norm_text(raw)
    name = post.get("new_name", "").strip()[:80]
    if name:
        district, _ = District.objects.get_or_create(name=name)
    else:
        chosen = post.get("district", "")
        district = District.objects.filter(pk=chosen).first() if chosen.isdigit() else None
    if district is None or not alias:
        raise ValueError("Выберите район из справочника или напишите новый.")
    if alias not in district.aliases:
        district.aliases = district.aliases + [alias]
        district.save(update_fields=["aliases"])
    normalize.reload_dictionaries()
    Property.objects.filter(source=item.payload.get("source", ""), external_id=item.payload.get("external_id", ""),
                            district_approx=True).update(district=district.name, district_approx=False)
    Property.objects.filter(source=item.payload.get("source", ""), external_id=item.payload.get("external_id", ""),
                            district="").update(district=district.name)
    _decide(item, "confirmed", user)
    return f"«{raw}» теперь считается районом «{district.name}». Остальные объявления обновятся при следующей очистке."


def _decide_address(item, action, user):
    # Контракт очистки: точку карточки принимает следующий clean_day, сам объект здесь не правится.
    # Застройщик выкладывает десятки квартир одного дома: решение по адресу действует на все его объявления.
    address = item.payload.get("address")
    items = ReviewItem.objects.filter(kind="address", status="open", payload__address=address) if address else [item]
    decided = 0
    for one in items:
        _decide(one, "confirmed" if action == "confirm" else "rejected", user)
        decided += 1
    if action == "confirm":
        return f"Точка принята, объявлений: {decided}. Они попадут в данные при следующей очистке."
    return f"Адрес отклонён, объявлений: {decided}."


def _queue_post(request):
    item = get_object_or_404(ReviewItem, pk=request.POST.get("item"))
    action = request.POST.get("action")
    if item.status != "open":
        messages.info(request, "Эта задача уже решена.")
        return item.kind
    if action not in ("confirm", "reject"):
        messages.error(request, "Неизвестное решение.")
        return item.kind
    try:
        with transaction.atomic():
            if item.kind == "duplicate":
                text = _decide_duplicate(item, action, request.user)
            elif item.kind == "district":
                text = _decide_district(item, action, request.POST, request.user)
            else:
                text = _decide_address(item, action, request.user)
    except ValueError as e:
        messages.error(request, str(e))
    else:
        messages.success(request, text)
    return item.kind


def _pair_rows(a, b):
    def show(p, fn):
        return fn(p) if p else "—"

    rows = [
        ("Адрес", lambda p: p.address or p.address_raw or "—"),
        ("Район", lambda p: p.district or "—"),
        ("Сделка и тип", lambda p: f"{p.get_deal_type_display()}, {p.get_property_type_display().lower()}"),
        ("Комнаты", lambda p: p.rooms if p.rooms is not None else "—"),
        ("Площадь, м²", lambda p: dashboards.num(p.area, 1)),
        ("Этаж", lambda p: f"{p.floor if p.floor is not None else '—'} из {p.floors_total or '—'}"),
        ("Цена", lambda p: "$" + dashboards.num(p.price_usd)),
        ("Цена за м²", lambda p: "$" + dashboards.price(p.price_per_m2)),
        ("Опубликовано", lambda p: f"{p.published_at:%d.%m.%Y}" if p.published_at else "—"),
        ("Источник", lambda p: p.get_source_display()),
    ]
    out = []
    for title, fn in rows:
        left, right = show(a, fn), show(b, fn)
        out.append({"title": title, "a": left, "b": right, "differs": str(left) != str(right)})
    return out


def _address_points(item):
    p = item.payload
    points = []
    if p.get("card_lat") is not None and p.get("card_lng") is not None:
        points.append([p["card_lat"], p["card_lng"], "#14181c", "Точка объявления", "", 7])
    if p.get("geo_lat") is not None and p.get("geo_lng") is not None:
        points.append([p["geo_lat"], p["geo_lng"], "#eb6834", "Дом по геокодеру", "", 7])
    return points


def _queue_csv(name):
    """Размеченные пары и другие решения: то, что сохраняет очередь."""
    rows = []
    for r in ReviewItem.objects.exclude(status="open").select_related("decided_by").order_by("-decided_at"):
        rows.append([r.get_kind_display(), r.key, r.get_status_display(), r.decided_by.get_username() if r.decided_by else "",
                     timezone.localtime(r.decided_at).date() if r.decided_at else None])
    table = Table("decisions", "Решения очереди", [("Очередь", "text"), ("Ключ", "text"), ("Решение", "text"), ("Кто решил", "text"), ("Когда", "date")], rows)
    return csv_response([table], name)


@staff_only
def queue(request):
    kinds = dict(ReviewItem.KINDS)
    if request.method == "POST":
        kind = _queue_post(request)
        query = {"kind": kind, "page": request.POST.get("page", 1)}
        return redirect(reverse("queue") + "?" + urlencode(query))
    if request.GET.get("format") == "csv":
        return _queue_csv("queue")
    kind = request.GET.get("kind") if request.GET.get("kind") in kinds else "duplicate"
    items = ReviewItem.objects.filter(kind=kind, status="open").select_related("property", "other").order_by("-created_at", "-pk")
    same_address = Counter()
    if kind == "address":
        by_address = {}
        for item in items:
            name = item.payload.get("address") or f"#{item.pk}"
            same_address[name] += 1
            by_address.setdefault(name, item)
        items = list(by_address.values())
    page = Paginator(items, QUEUE_PAGE[kind]).get_page(request.GET.get("page"))
    context = {"kind": kind, "page": page, "decided": ReviewItem.objects.exclude(status="open").count(),
               "counts": [(k, label, ReviewItem.objects.filter(kind=k, status="open").count()) for k, label in ReviewItem.KINDS]}
    if kind == "duplicate":
        context["pairs"] = [{"item": i, "rows": _pair_rows(i.property, i.other)} for i in page]
    elif kind == "district":
        context["districts"] = District.objects.order_by("name")
    else:
        context["addresses"] = [{"item": i, "p": i.payload, "points": _address_points(i), "map_id": f"pair-map-{i.pk}",
                                 "data_id": f"pair-data-{i.pk}", "title": i.payload.get("fields", {}).get("title", ""),
                                 "same": same_address[i.payload.get("address") or f"#{i.pk}"],
                                 "name": i.payload.get("address") or i.payload.get("address_raw") or "Адрес не указан"} for i in page]
    return render(request, "warehouse/queue.html", context)
