"""Фоновая работа после правок администратора: сайт отвечает, пока данные пересчитываются."""
import io
import threading

from django.core.management import call_command
from django.db import connections
from django.utils import timezone

from warehouse import marts
from warehouse.models import PipelineRun
from warehouse.runlog import track

from . import cleaning, maps

_lock = threading.Lock()
_state = {"running": False, "again": False}


def _spawn(fn):
    threading.Thread(target=fn, daemon=True).start()


def is_running():
    return _state["running"]


def recompute(day=None):
    """Снимок базы на сегодня, оценки модели, витрины, показатели качества."""
    from pricing import valuation
    day = day or timezone.localdate()
    with track("manual_refresh", "refresh", day) as run:
        run.rows = cleaning.snapshot_active(day)
        marts.build_day(day)
        try:
            valuation.score_all()
        except Exception as e:  # модель могла ещё не обучаться: объявления видны и без оценки
            run.message = f"Оценки не обновлены: {e}"[:300]
        marts.build_monthly(day)
        call_command("quality_report", f"--date={day}", stdout=io.StringIO())
        maps.invalidate()


def _work():
    try:
        while True:
            with _lock:
                _state["again"] = False
            recompute()
            with _lock:
                if not _state["again"]:
                    return
    finally:
        _state["running"] = False
        connections.close_all()


def refresh():
    """Запустить пересчёт. Если он уже идёт, он повторится с новыми данными."""
    with _lock:
        if _state["running"]:
            _state["again"] = True
            return
        _state["running"] = True
    _spawn(_work)


def last_run():
    return PipelineRun.objects.filter(dag="manual_refresh").order_by("-started_at").first()
