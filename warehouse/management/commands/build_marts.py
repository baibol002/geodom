from datetime import date

from django.core.management.base import BaseCommand
from django.utils import timezone

from warehouse import marts
from warehouse.runlog import track


class Command(BaseCommand):
    help = "Собрать витрины хранилища за дату из silver и пересчитать месячные ряды"

    def add_arguments(self, parser):
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")

    def handle(self, *args, **options):
        day = options["date"] or timezone.localdate()
        with track("build_marts", "build_marts", day) as run:
            daily = marts.build_day(day)
            monthly = marts.build_monthly(day)
            run.rows = daily["snapshots"]
            run.message = (f"снимков {daily['snapshots']}, сот {daily['hex']}, районов {daily['district']}, "
                           f"месячных строк {monthly['snapshot']} и {monthly['published']}")
            if not daily["snapshots"]:
                run.message = f"silver за {day} нет, дневные витрины не менялись; " + run.message
        self.stdout.write(run.message)
