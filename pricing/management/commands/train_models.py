from datetime import date

from django.core.management.base import BaseCommand
from django.utils import timezone

from warehouse.runlog import track


class Command(BaseCommand):
    help = "Обучить модели оценки продажи и аренды, выбрать рабочие версии, записать оценки в объявления"

    def add_arguments(self, parser):
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")

    def handle(self, *args, **options):
        from pricing import valuation
        day = options["date"] or timezone.localdate()
        with track("train_models", "train_models", day) as run:
            rows, scored = valuation.train_all(day)
            run.rows = scored
            run.message = "; ".join(f"{r.version}: {r.get_status_display()}" for r in rows) + f"; оценено объявлений: {scored}"
            self.stdout.write(run.message)
