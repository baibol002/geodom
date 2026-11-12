from django.contrib import messages
from django.contrib.auth.models import User
from django.contrib.auth.decorators import user_passes_test
from django.core.paginator import Paginator
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from config import access
from warehouse import external
from warehouse.models import FactMaterialPrice

from . import jobs, staff
from .models import Property, RejectedListing, ReviewItem

staff_only = user_passes_test(lambda u: u.is_active and u.is_staff)


def _running_import():
    run = staff.last_import()
    return run is not None and run.finished_at is None


@staff_only
def panel(request):
    active = Property.objects.filter(is_active=True)
    by_source = dict(active.values_list("source").annotate(n=Count("id")))
    labels = dict(Property.SOURCES)
    context = {
        "active": active.count(), "sources": [(labels.get(k, k), v) for k, v in by_source.items()],
        "manual": by_source.get("manual", 0),
        "fixable": RejectedListing.objects.filter(reason__in=staff.FIXABLE).count(),
        "queue": ReviewItem.objects.filter(status="open").count(), "materials": FactMaterialPrice.objects.count(),
        "busy": jobs.is_running(), "last_refresh": jobs.last_run(), "last_import": staff.last_import(),
        "importing": _running_import(),
        "pro_requests": User.objects.filter(groups__name=access.REQUEST_GROUP).order_by("date_joined"),
    }
    return render(request, "staff/panel.html", context)


@staff_only
@require_POST
def pro_grant(request, pk):
    user = get_object_or_404(User, pk=pk)
    access.grant_pro(user)
    messages.success(request, f"Pro включён для {user.username}.")
    return redirect("staff")


@staff_only
@require_POST
def refresh(request):
    jobs.refresh()
    messages.success(request, "Пересчёт запущен. Сайт в это время работает.")
    return redirect("staff")


@staff_only
def add(request):
    form = staff.ListingForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        prop, reason = staff.add_listing(form.cleaned_data)
        if prop:
            messages.success(request, f"Объявление добавлено: {prop.address}. Карта и дашборды обновятся через несколько секунд.")
            return redirect("staff_add")
        form.add_error(None, reason)
    return render(request, "staff/add.html", {"form": form, "districts": staff.districts()})


@staff_only
def rejected(request):
    reason = request.GET.get("reason") if request.GET.get("reason") in staff.FIXABLE else ""
    rows = RejectedListing.objects.filter(reason__in=staff.FIXABLE)
    labels = dict(RejectedListing.REASONS)
    counts = dict(rows.values_list("reason").annotate(n=Count("id")))
    reasons = [(code, labels[code], counts.get(code, 0)) for code in staff.FIXABLE]
    if reason:
        rows = rows.filter(reason=reason)
    page = Paginator(rows.order_by("-seen_on", "-pk"), 25).get_page(request.GET.get("page"))
    records = staff.records_by_id(page.object_list)
    items = [{"row": r, "raw": records.get((r.source, r.external_id))} for r in page]
    return render(request, "staff/rejected.html", {"page": page, "items": items, "reasons": reasons, "reason": reason})


@staff_only
def fix(request, pk):
    row = get_object_or_404(RejectedListing, pk=pk)
    raw = staff.bronze_record(row)
    initial = {"lat": raw.lat, "lng": raw.lng} if raw and raw.lat and raw.lng else {}
    form = staff.FixForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        prop, reason = staff.apply_fix(row, form.cleaned_data, request.user)
        if prop:
            messages.success(request, f"Объявление принято: {prop.address}.")
            return redirect(reverse("staff_rejected"))
        form.add_error(None, reason)
    return render(request, "staff/fix.html", {"row": row, "raw": raw, "form": form})


@staff_only
def table(request):
    if request.method == "POST":
        upload = request.FILES.get("file")
        if not upload:
            messages.error(request, "Выберите файл.")
            return redirect("staff_import")
        rows, errors = staff.parse_table(upload.read())
        if not rows:
            messages.error(request, " ".join(errors[:5]) or "В файле нет строк с данными.")
            return redirect("staff_import")
        staff.start_import(rows, errors)
        messages.success(request, f"Таблица загружена: строк {len(rows)}. Адреса без координат проверяются по одному в секунду.")
        return redirect("staff_import")
    return render(request, "staff/import.html", {"last": staff.last_import(), "running": _running_import(),
                                                 "columns": list(staff.CSV_COLUMNS)})


@staff_only
def template(request):
    header = ";".join(staff.CSV_COLUMNS)
    sample = "продажа;квартира;Киевская;95;Центр;85000;USD;64;2;5;9;евроремонт;кирпич;2018;;;;2026-10-20;"
    response = HttpResponse(f"﻿{header}\r\n{sample}\r\n".encode("utf-8"), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="geodom-objavleniya.csv"'
    return response


SERIES = {"materials": (external.MATERIALS_CSV, external.parse_materials, "materials", external.load_materials),
          "rates": (external.RATES_CSV, external.parse_rates, "rates", external.load_rates)}


@staff_only
def series(request):
    if request.method == "POST":
        kind = request.POST.get("kind")
        upload = request.FILES.get("file")
        if kind not in SERIES or not upload:
            messages.error(request, "Выберите файл.")
            return redirect("staff_series")
        path, parse, source, load = SERIES[kind]
        try:
            text = upload.read().decode("utf-8-sig")
            rows = parse(text)
        except (UnicodeDecodeError, ValueError) as e:
            messages.error(request, f"Файл не принят: {e}")
            return redirect("staff_series")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        failed = external.load_all(timezone.localdate(), series=[(kind, source, load)])
        if failed:
            messages.error(request, f"Файл не загружен: {failed[kind]}")
        else:
            messages.success(request, f"Загружено строк: {len(rows)}. Новые признаки попадут в модель при следующем обучении.")
            jobs.refresh()
        return redirect("staff_series")
    return render(request, "staff/series.html", {"materials": FactMaterialPrice.objects.count(),
                                                 "material_codes": list(external.MATERIALS)})
