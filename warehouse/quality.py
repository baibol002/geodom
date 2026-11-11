"""Метрики качества (раздел 9 ТЗ). Дашборд и API берут цифры только отсюда: build_quality считает, get_quality читает.

Все доли в процентах 0-100, чтобы выводить их через |pct. Показатель, который не из чего посчитать, равен None.
"""
from datetime import datetime, time, timedelta

import pandas as pd
from django.conf import settings
from django.db.models import Count
from django.utils import timezone
from scipy import stats

from realty.models import Property, RejectedListing, ReviewItem

from . import lake
from .marts import date_key, prepare
from .models import FactListingSnapshot, PipelineRun, QualityDaily

DRIFT_MIN_SAMPLE = 30  # меньше 30 объявлений в окне: тест Колмогорова-Смирнова ничего надёжного не скажет
DRIFT_P_VALUE = 0.01
COMPLETENESS = {"price": "price_usd", "area": "area", "rooms": "rooms", "floor": "floor",
                "condition": "condition", "material": "material"}


def _share(part, whole):
    return round(100 * float(part) / whole, 2) if whole else None


def _completeness(d):
    filled = {}
    for name, column in COMPLETENESS.items():
        present = d[column].notna() & ~d[column].isin(["", "unknown"])
        filled[name] = _share(present.sum(), len(d))
    return filled


def _freshness(day, sources):
    """Часы с последнего успешного сбора на конец даты. Пересчёт прошлой даты даёт то же число."""
    end = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))
    moment = min(timezone.now(), end)
    hours = {}
    for source in sources:
        run = PipelineRun.objects.filter(task="ingest", status="success", source=source,
                                         finished_at__lte=moment).order_by("-finished_at").first()
        hours[source] = round((moment - run.finished_at).total_seconds() / 3600, 1) if run else None
    return hours


def _ks(recent, base):
    n_recent, n_base = len(recent), len(base)
    if min(n_recent, n_base) < DRIFT_MIN_SAMPLE:
        return {"n_recent": n_recent, "n_base": n_base, "statistic": None, "pvalue": None, "drifted": None,
                "status": "мало данных"}
    test = stats.ks_2samp(recent, base)
    drifted = bool(test.pvalue < DRIFT_P_VALUE)
    return {"n_recent": n_recent, "n_base": n_base, "statistic": round(float(test.statistic), 4),
            "pvalue": float(f"{test.pvalue:.4g}"), "drifted": drifted,
            "status": "дрейф" if drifted else "нет дрейфа"}


def _drift(day):
    """Неделя против предыдущих 4 недель по чистым снимкам, отдельно для продажи и аренды.

    Из окна берётся один, последний снимок объявления: ежедневные повторы одних и тех же объявлений
    раздули бы размер выборки и дали ложную значимость. Объявление, живущее в обоих окнах, входит в оба:
    тест от этого осторожнее, небольшой сдвиг только в новых объявлениях он может не заметить.
    """
    week_from = date_key(day - timedelta(days=6))
    rows = FactListingSnapshot.objects.filter(
        is_clean=True, date_id__gte=date_key(day - timedelta(days=34)), date_id__lte=date_key(day),
    ).values_list("listing_id", "date_id", "deal_type", "price_per_m2", "area")
    d = pd.DataFrame(list(rows), columns=["listing_id", "date_id", "deal_type", "price_per_m2", "area"])
    d["recent"] = d["date_id"] >= week_from
    d = d.sort_values("date_id").drop_duplicates(["listing_id", "recent"], keep="last")
    drift = {}
    for deal, _ in Property.DEALS:
        part = d[d["deal_type"] == deal]
        recent, base = part[part["recent"]], part[~part["recent"]]
        drift[deal] = {c: _ks(recent[c].to_numpy(float), base[c].to_numpy(float)) for c in ("price_per_m2", "area")}
    return drift


def _rejected(rows, viewed):
    """Число и доля пропусков по каждой причине среди просмотренных объявлений."""
    counts = dict(rows.values_list("reason").annotate(n=Count("id")))
    labels = dict(RejectedListing.REASONS)
    total = sum(counts.values())
    return {"viewed": viewed, "total": total, "share": _share(total, viewed),
            "reasons": [{"code": code, "label": labels.get(code, code), "count": counts.get(code, 0),
                         "share": _share(counts.get(code, 0), viewed)} for code in labels | counts]}


def compute(day):
    """Посчитать метрики за дату, не записывая их."""
    raw = lake.read_silver(day)
    d = prepare(raw) if not raw.empty else None
    rejected_today = RejectedListing.objects.filter(seen_on=day)
    # Перенесённые из прошлых дней строки в снимке есть, но в этот день их никто не просматривал.
    fresh = raw[~raw["carried"].fillna(False).astype(bool)] if "carried" in raw else raw
    accepted = 0 if raw.empty else len(fresh)
    viewed = accepted + rejected_today.count()

    by_source = dict(rejected_today.values_list("source").annotate(n=Count("id")))
    accepted_by_source = {} if raw.empty else {k: int(v) for k, v in fresh["source"].value_counts().items()}
    sources = sorted(set(settings.ENABLED_SOURCES) | set(by_source) | set(accepted_by_source))
    counts = {s: {"viewed": accepted_by_source.get(s, 0) + by_source.get(s, 0),
                  "accepted": accepted_by_source.get(s, 0), "rejected": by_source.get(s, 0)} for s in sources}

    week = [day - timedelta(days=i) for i in range(7)]
    rejected_week = RejectedListing.objects.filter(seen_on__range=(week[-1], day))
    viewed_week = rejected_week.count() + sum(len(lake.read_silver(x)) for x in week)

    if d is None:
        completeness = {name: None for name in COMPLETENESS}
        reliable = duplicates = outliers = None
    else:
        unique = d[~d["is_duplicate"]]
        completeness = _completeness(d)
        reliable = _share((unique["geo_precision"].isin(["exact", "street"]) & ~unique["geo_suspect"]).sum(), len(unique))
        duplicates = _share(d["is_duplicate"].sum(), len(d))
        outliers = _share(unique["is_outlier"].sum(), len(unique))

    drift = _drift(day)
    active = Property.objects.filter(is_active=True, duplicate_of__isnull=True)
    open_tasks = dict(ReviewItem.objects.filter(status="open").values_list("kind").annotate(n=Count("id")))
    return {
        "date": day.isoformat(),
        "viewed": viewed,
        "accepted": accepted,
        "counts": counts,
        "completeness": completeness,
        "reliable_geo_share": reliable,
        "district_approx_share": _share(active.filter(district_approx=True).count(), active.count()),
        "duplicates_share": duplicates,
        "outliers_share": outliers,
        "freshness_hours": _freshness(day, sources),
        "drift": drift,
        "drift_detected": any(v["drifted"] for columns in drift.values() for v in columns.values()),
        "rejected": {"day": _rejected(rejected_today, viewed), "week": _rejected(rejected_week, viewed_week)},
        "review_open": {kind: open_tasks.get(kind, 0) for kind, _ in ReviewItem.KINDS},
    }


def build_quality(day):
    """Посчитать метрики и записать в QualityDaily. Повторный запуск за дату заменяет строку."""
    metrics = compute(day)
    QualityDaily.objects.update_or_create(date=day, defaults={"metrics": metrics})
    return metrics


def get_quality(day=None):
    """Метрики за дату; None, если их ещё нет.

    Без даты: последний день сбора с сайтов. День, когда администратор внёс пару объявлений, не описывает приём данных.
    """
    if day:
        row = QualityDaily.objects.filter(date=day).first()
        return row.metrics if row else None
    rows = list(QualityDaily.objects.order_by("-date")[:60])
    for row in rows:
        if any(source != "manual" and c.get("viewed") for source, c in (row.metrics.get("counts") or {}).items()):
            return row.metrics
    return rows[0].metrics if rows else None


def quality_history(days=30):
    """Последние дни для графиков: [{"date": дата, ...метрики}] от старых к новым."""
    rows = QualityDaily.objects.order_by("-date")[:days]
    return [row.metrics for row in reversed(rows)]
