from datetime import date

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from warehouse.models import PipelineRun
from warehouse.runlog import track

# Шаги по порядку: команда и шаги, без успеха которых она не запускается. Новый шаг дописывается сюда.
STEPS = [
    ("ingest", []),
    ("clean", ["ingest"]),
    ("external_data", []),
    ("build_marts", ["clean"]),
    ("quality_report", []),
    ("train_models", ["build_marts"]),
    ("forecast", ["train_models"]),
]


class Command(BaseCommand):
    help = "Выполнить шаги конвейера за дату. Упавший шаг останавливает только зависимые от него."

    def add_arguments(self, parser):
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")

    def handle(self, *args, **options):
        day = options["date"] or timezone.localdate()
        results, failed = {}, []
        # Журнал: одна строка на запуск конвейера. Свои строки шаги пишут сами через track.
        with track("pipeline", "pipeline", day) as run:
            for step, needs in STEPS:
                blocked = [n for n in needs if results.get(n) in ("сбой", "не запущен", "подозрительно")]
                if step == "ingest" and not settings.ENABLED_SOURCES:
                    results[step] = "пропущен"
                    self.stdout.write("ingest пропущен: ни один источник не включён (GEODOM_SOURCES)")
                elif blocked:
                    results[step] = "не запущен"
                    self.stdout.write(f"{step} не запущен: не выполнен {', '.join(blocked)}")
                else:
                    results[step] = self._run(step, day, failed)
            run.message = "; ".join(f"{step}: {result}" for step, result in results.items())
            if failed:
                run.status = "failed"
                run.message += "\n" + "\n".join(failed)
        if failed:
            raise CommandError("\n".join(failed))

    def _run(self, step, day, failed):
        since = timezone.now()
        error = None
        try:
            call_command(step, f"--date={day}", stdout=self.stdout, stderr=self.stderr)
        except Exception as e:
            error = e
            failed.append(f"{step}: {e}")
            self.stderr.write(f"{step}: сбой: {e}")
        # Шаг по источникам пишет строку на каждый источник: сбой одного не останавливает те, что успели.
        runs = PipelineRun.objects.filter(task=step, run_date=day, started_at__gte=since).exclude(source="")
        statuses = set(runs.values_list("status", flat=True))
        if "success" in statuses:
            return "частично" if error else "успех"
        if "suspicious" in statuses:  # меньше половины вчерашнего объёма: такие данные дальше не идут
            return "подозрительно"
        return "сбой" if error else "успех"
