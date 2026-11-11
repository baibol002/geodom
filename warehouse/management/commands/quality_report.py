from datetime import date

from django.core.management.base import BaseCommand
from django.utils import timezone

from warehouse.quality import build_quality
from warehouse.runlog import track


class Command(BaseCommand):
    help = "Посчитать метрики качества за дату"

    def add_arguments(self, parser):
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")

    def handle(self, *args, **options):
        day = options["date"] or timezone.localdate()
        with track("quality_report", "quality_report", day) as run:
            metrics = build_quality(day)
            run.rows = metrics["viewed"]
            run.message = f"просмотрено {metrics['viewed']}, принято {metrics['accepted']}"
        self.stdout.write(run.message)
