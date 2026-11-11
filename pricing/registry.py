"""Версии моделей: файл в settings.MODELS_DIR, строка ModelVersion, запись в MLflow, правило рабочей версии."""
import hashlib
import os
import threading
from datetime import timedelta

import joblib
from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from config.charts import num
from warehouse.models import PipelineRun

from .models import ModelVersion

TOLERANCE = 1.02  # раздел 10: новая версия не хуже текущей более чем на 2%
STUCK_AFTER = timedelta(hours=2)  # строка running старше этого срока осталась от упавшего процесса
TRAIN_COMMANDS = {"valuation": ["train_models"], "forecast": ["forecast"], "chat": ["train_chat"],
                  "all": ["train_models", "forecast"]}


def data_hash(*values):
    return hashlib.sha1(repr(values).encode()).hexdigest()[:8]


def decide(error, baseline, current):
    """Раздел 10, жизненный цикл: (статус, причина). Меньше ошибка — лучше."""
    if error is None:
        return "rejected", "нет метрики на отложенных данных"
    if baseline is not None and error >= baseline:
        return "rejected", f"ошибка {num(error, 2)} не ниже базовой {num(baseline, 2)}"
    if current is not None and error > current * TOLERANCE:
        return "rejected", f"ошибка {num(error, 2)} хуже рабочей версии {num(current, 2)} более чем на 2%"
    return "active", ""


def active(kind, deal=""):
    return ModelVersion.objects.filter(kind=kind, deal_type=deal, status="active").order_by("-trained_at").first()


def save(kind, deal, version, algorithm, metrics=None, params=None, importances=None, data_version="", artifact=None,
         notes="", error=None, baseline=None, status=None):
    """Записать версию. Та же версия при повторном запуске обновляется, новая строка не появляется.

    artifact — любой объект joblib. error и baseline — ошибка на отложенных данных и ошибка базовой модели.
    status задают напрямую, когда сравнивать нечего: например, модель не обучалась.
    """
    metrics = dict(metrics or {})
    if error is not None:
        metrics["error"] = error
    if baseline is not None:
        metrics["baseline_error"] = baseline
    current = ModelVersion.objects.filter(kind=kind, deal_type=deal, status="active").exclude(version=version).first()
    if status is None:
        if error is None and baseline is None:
            status, reason = "active", ""  # чату не с чем сравнивать
        else:
            status, reason = decide(error, baseline, (current.metrics or {}).get("error") if current else None)
        if reason:
            notes = f"{notes} Не стала рабочей: {reason}.".strip()
    path = ""
    if artifact is not None:
        settings.MODELS_DIR.mkdir(parents=True, exist_ok=True)
        path = str(settings.MODELS_DIR / f"{version}.joblib")
        joblib.dump(artifact, path)
    row, _ = ModelVersion.objects.update_or_create(version=version, defaults=dict(
        kind=kind, deal_type=deal, algorithm=algorithm, status=status, metrics=metrics, params=params or {},
        importances=importances or [], data_version=data_version, artifact=path, notes=notes))
    if status == "active":
        ModelVersion.objects.filter(kind=kind, deal_type=deal, status="active").exclude(pk=row.pk).update(status="candidate")
    run_id, problem = _mlflow(row, path)
    row.mlflow_run_id = run_id
    if problem:
        row.notes = f"{row.notes} {problem}".strip()
    row.save(update_fields=["mlflow_run_id", "notes"])
    return row


def load_artifact(row):
    return joblib.load(row.artifact) if row.artifact and os.path.exists(row.artifact) else None


def _numbers(tree, prefix=""):
    """Вложенные метрики в плоский словарь для MLflow: «algorithms.lightgbm.mape».

    MLflow пишет каждую метрику отдельным файлом, а на Windows путь ограничен 260 символами: имена должны быть короткими.
    """
    out = {}
    for key, value in (tree or {}).items():
        if key in ("coverage_n", "levels"):
            if key == "levels":
                out.update(_numbers(value, prefix))
            continue
        name = prefix + {"seasonal_naive": "snaive"}.get(key, key)
        if isinstance(value, dict):
            out.update(_numbers(value, name + "."))
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            out[name] = float(value)
    return out


def _mlflow(row, path):
    """Недоступность MLflow не должна ронять обучение: причина уходит в notes."""
    uri = settings.MLFLOW_TRACKING_URI
    if not uri:
        return "", "MLflow не настроен."
    try:
        os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
        # mlflow-skinny без SQLAlchemy умеет писать только в папку; MLflow 3 требует явно разрешить такой режим.
        os.environ.setdefault("MLFLOW_ALLOW_FILE_STORE", "true")
        os.environ.setdefault("MLFLOW_HTTP_REQUEST_MAX_RETRIES", "1")
        os.environ.setdefault("MLFLOW_HTTP_REQUEST_TIMEOUT", "5")
        import mlflow
        mlflow.set_tracking_uri(uri)
        mlflow.set_experiment(f"geodom-{row.kind}")
        with mlflow.start_run(run_name=row.version) as run:
            mlflow.set_tags({"deal": row.deal_type, "data_version": row.data_version, "status": row.status})
            params = {k: str(v)[:400] for k, v in (row.params or {}).items() if isinstance(v, (str, int, float, bool))}
            mlflow.log_params({"algorithm": row.algorithm, **params})
            numbers = _numbers(row.metrics)
            if numbers:
                mlflow.log_metrics(numbers)
            if path:
                mlflow.log_artifact(path)
            return run.info.run_id, ""
    except Exception as e:
        return "", f"MLflow недоступен: {str(e)[:200]}"


def running():
    """Незавершённое ручное обучение. Зависшая строка от упавшего процесса запуск не блокирует."""
    return PipelineRun.objects.filter(dag="manual_train", status="running",
                                      started_at__gte=timezone.now() - STUCK_AFTER).first()


def start_training(model="all"):
    """Запустить обучение в фоновом потоке. Вернуть строку журнала; её статус читает страница «Модели»."""
    run = PipelineRun.objects.create(dag="manual_train", task=model, run_date=timezone.localdate())
    threading.Thread(target=_work, args=(run.pk, model), daemon=True).start()
    return run


def _work(run_id, model):
    run = PipelineRun.objects.get(pk=run_id)
    try:
        for command in TRAIN_COMMANDS[model]:
            call_command(command)
        run.status = "success"
    except Exception as e:
        run.status, run.message = "failed", str(e)[:2000]
    finally:
        run.finished_at = timezone.now()
        run.save()
        connection.close()
