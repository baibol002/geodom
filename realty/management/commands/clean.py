from datetime import date

from django.core.management.base import BaseCommand
from django.utils import timezone

from realty.cleaning import clean_day
from warehouse.runlog import track


class Command(BaseCommand):
    help = "Очистить bronze за дату: валидатор, Property, журнал пропусков, очередь проверки, silver"

    def add_arguments(self, parser):
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")
        parser.add_argument("--source", choices=["house", "lalafo", "manual", "demo"], help="по умолчанию все источники")

    def handle(self, *args, **options):
        day = options["date"] or timezone.localdate()
        source = options["source"]
        with track("clean_listings", "clean", day, source or "") as run:
            result = clean_day(day, sources=[source] if source else None)
            run.rows = result["accepted"]
            run.message = (f"Из bronze {result['bronze']}: принято {result['accepted']}, пропущено "
                           f"{result['rejected']} (из них на проверке {result['review']}), новых дубликатов "
                           f"{result['duplicate_links']}, снято {result['deactivated']}")
        self.stdout.write(f"{day}: {run.message}")
