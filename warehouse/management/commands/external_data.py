from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from warehouse import external


class Command(BaseCommand):
    help = "Загрузить внешние ряды: курс Нацбанка, ставки и материалы из CSV"

    def add_arguments(self, parser):
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")

    def handle(self, *args, **options):
        failed = external.load_all(options["date"] or timezone.localdate())
        if failed:
            raise CommandError("; ".join(f"{name}: {error}" for name, error in failed.items()))
        self.stdout.write("Внешние ряды загружены")
