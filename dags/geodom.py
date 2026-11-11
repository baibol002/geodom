"""Расписание конвейера (раздел 7 ТЗ). Логики здесь нет: задачи вызывают те же команды manage.py, что и без Airflow."""
import os
from datetime import timedelta

import pendulum
from airflow import DAG
from airflow.operators.bash import BashOperator
from airflow.operators.trigger_dagrun import TriggerDagRunOperator

MANAGE = f"{os.environ.get('GEODOM_PYTHON', 'python')} {os.environ.get('GEODOM_HOME', '/app')}/manage.py"
START = pendulum.datetime(2026, 1, 1, tz="Asia/Bishkek")
ARGS = {"retries": 3, "retry_delay": timedelta(minutes=5), "retry_exponential_backoff": True,
        "max_retry_delay": timedelta(hours=1)}
# Дата снимка — местная дата запуска. Следующий поток получает её в conf, поэтому все шаги работают над одним днём.
DAY = "{{ (dag_run.conf or {}).get('date') or data_interval_end.in_timezone('Asia/Bishkek').to_date_string() }}"
# Код 99 Airflow считает пропуском: пока сбор не разрешён, поток не падает и следующие шаги не запускаются.
SOURCES_ENABLED = '[ -n "$GEODOM_SOURCES" ] || { echo "Сбор выключен: GEODOM_SOURCES пуст"; exit 99; }'


def flow(dag_id, schedule, description):
    return DAG(dag_id, schedule=schedule, start_date=START, catchup=False, max_active_runs=1, default_args=ARGS,
               description=description, tags=["geodom"])


def step(command, task_id=None, before="", dated=True):
    date = f" --date {DAY}" if dated else ""
    prefix = f"{before}; " if before else ""
    return BashOperator(task_id=task_id or command, bash_command=f"{prefix}{MANAGE} {command}{date}")


def start(dag_id):
    return TriggerDagRunOperator(task_id=f"start_{dag_id}", trigger_dag_id=dag_id, conf={"date": DAY})


with flow("ingest_listings", "0 2 * * *", "Сбор объявлений: парсинг, bronze") as ingest_listings:
    step("ingest", before=SOURCES_ENABLED) >> start("clean_listings")

with flow("clean_listings", None, "Очистка: разбор, район, геокодинг, H3, дубликаты, silver и Property") as clean_listings:
    step("clean") >> start("build_marts")

with flow("external_data", "0 1 * * *", "Курс ежедневно, ставки и материалы из CSV") as external_data:
    step("external_data")

with flow("build_marts", None, "Снимки и агрегаты по сотам, районам и месяцам") as build_marts:
    step("build_marts")

with flow("quality_report", "0 5 * * *", "Показатели качества данных") as quality_report:
    step("quality_report")

with flow("train_models", "0 3 * * 0", "Обучение оценки и прогноза, сравнение с текущей версией, MLflow") as train_models:
    step("train_models") >> start("forecast")

with flow("forecast", "0 4 1 * *", "Прогноз в fact_forecast") as forecast:
    step("forecast")

with flow("train_chat", None, "Обучение разбора реплик чата, по запросу") as train_chat:
    step("train_chat", dated=False)
