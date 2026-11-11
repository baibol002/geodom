from datetime import date

from django.core.management.base import BaseCommand
from django.utils import timezone

from warehouse.runlog import track


class Command(BaseCommand):
    help = "Проверить алгоритмы прогноза, записать версию и заполнить fact_forecast"

    def add_arguments(self, parser):
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")

    def handle(self, *args, **options):
        from pricing import forecasting
        day = options["date"] or timezone.localdate()
        with track("forecast", "forecast", day) as run:
            results = forecasting.run(day)
            run.rows = sum(r["rows"] for r in results)
            run.message = "; ".join(f"{r['deal']}: строк {r['rows']}, {r.get('version', r.get('reason', ''))}" for r in results)
            self.stdout.write(run.message)
