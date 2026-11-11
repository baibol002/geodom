from datetime import date

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone

from pricing.models import ModelVersion
from pricing.views import ALGORITHMS as NAMES


class Command(BaseCommand):
    help = "Обучить аналитик цен и вывести MAE и R² всех алгоритмов на отложенной проверке"

    def add_arguments(self, parser):
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")

    def handle(self, *args, **options):
        day = options["date"] or timezone.localdate()
        call_command("train_models", f"--date={day}", stdout=self.stdout)
        for deal, title in (("sale", "Продажа"), ("rent", "Аренда")):
            version = ModelVersion.objects.filter(kind="valuation", deal_type=deal).first()
            if version is None:
                self.stdout.write(f"{title}: модель не обучена, данных мало")
                continue
            unit = "$/м²" if deal == "sale" else "$/м² в месяц"
            self.stdout.write(f"{title} ({unit}), версия {version.version}, {version.get_status_display().lower()}:")
            for name, m in (version.metrics.get("algorithms") or {}).items():
                self.stdout.write(f"  {NAMES.get(name, name):<34} MAE {m.get('mae', float('nan')):.1f}, R² {m.get('r2') or float('nan'):.3f}, "
                                  f"MAPE {m.get('mape', float('nan')):.1f}%")
            active = ModelVersion.objects.filter(kind="valuation", deal_type=deal, status="active").first()
            self.stdout.write(f"  На сайте работает LightGBM, версия {active.version if active else 'нет'}")
