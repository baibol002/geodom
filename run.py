#!/usr/bin/env python
"""Запуск сайта одной командой: python run.py."""
import os
import secrets
import sys
import tempfile
import threading
from datetime import timedelta

sys.pycache_prefix = os.path.join(tempfile.gettempdir(), "geodom-pycache")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connections
from django.utils import timezone

from realty.models import Property
from warehouse.models import PipelineRun

STALE_AFTER = timedelta(hours=20)


def update_in_background():
    def work():
        try:
            call_command("pipeline")
            print("Данные обновлены")
        except Exception as e:
            print(f"Обновление данных не удалось: {e}")
        finally:
            connections.close_all()
    threading.Thread(target=work, daemon=True).start()


def ingest_is_stale():
    last = PipelineRun.objects.filter(task="ingest", status="success", source__in=settings.ENABLED_SOURCES) \
        .order_by("-finished_at").first()
    return last is None or timezone.now() - last.finished_at > STALE_AFTER


def main():
    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    call_command("migrate", verbosity=0)

    from realty.normalize import load_dictionaries
    load_dictionaries()

    users = get_user_model()
    if not users.objects.exists():
        password = secrets.token_urlsafe(12)
        users.objects.create_superuser("admin", password=password)
        print(f"Создан администратор: admin, пароль {password} (показывается один раз)")

    empty = not Property.objects.exists()
    if settings.ENABLED_SOURCES:
        if empty or ingest_is_stale():
            print(f"Обновляю данные в фоне: {', '.join(settings.ENABLED_SOURCES)}. Сайт уже работает.")
            update_in_background()
    elif empty:
        print("Загружаю демонстрационные данные")
        call_command("seed_demo")
        call_command("quality_report")
        print("Обучаю модели оценки, прогноза и чата: это первый запуск, потом обучение не повторяется")
        call_command("train_models")
        call_command("forecast")
        call_command("train_chat")
        print("Данные демонстрационные, не настоящие. Реальный сбор включается переменной GEODOM_SOURCES=house,lalafo, "
              "только с письменного разрешения этих сайтов.")

    if os.environ.get("RUN_MAIN") != "true":  # при перезапуске после правки кода адрес второй раз не печатаем
        print("Сайт: http://127.0.0.1:8000")
    # Сервер сам перезапускается, когда меняется код: открытый сайт всегда показывает последнюю версию.
    call_command("runserver", "127.0.0.1:8000", use_reloader=True)


if __name__ == "__main__":
    main()
