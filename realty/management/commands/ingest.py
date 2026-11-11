from datetime import date

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from realty.models import Property
from realty.scrapers import base, house, lalafo
from warehouse import lake
from warehouse.models import PipelineRun
from warehouse.runlog import track

MODULES = {"house": house, "lalafo": lalafo}
AGREEMENTS = {"house": "house.kg запрещает автоматический сбор без письменного разрешения (соглашение, п. 12.3 и 14.1)",
              "lalafo": ("lalafo.kg запрещает автоматический сбор без письменного разрешения "
                         "(соглашение, п. 2.21 и 2.22.2)")}


def refusal(names):
    reasons = "; ".join(AGREEMENTS[n] for n in names)
    example = ",".join(names)
    return (f"Сбор выключен: {reasons}. Когда разрешение получено, включите источник переменной окружения "
            f"GEODOM_SOURCES, например GEODOM_SOURCES={example}. Запросы к сайтам не отправлялись.")


class Command(BaseCommand):
    help = "Собрать объявления из разрешённых источников и записать в bronze"

    def add_arguments(self, parser):
        parser.add_argument("--source", choices=["house", "lalafo", "all"], default="all")
        parser.add_argument("--deal", choices=["sale", "rent", "all"], default="all")
        parser.add_argument("--type", dest="ptype", choices=["apartment", "house", "all"], default="all")
        parser.add_argument("--pages", type=int, default=5)
        parser.add_argument("--first-page", type=int, default=1, help="с какой страницы начать")
        parser.add_argument("--date", type=date.fromisoformat, help="ГГГГ-ММ-ДД, по умолчанию сегодня")

    def handle(self, *args, **options):
        day = options["date"] or timezone.localdate()
        names = list(MODULES) if options["source"] == "all" else [options["source"]]
        allowed = [n for n in names if n in settings.ENABLED_SOURCES]
        refused = [n for n in names if n not in allowed]
        if refused and (options["source"] != "all" or not allowed):
            with track("ingest_listings", "ingest", day, options["source"] if options["source"] != "all" else ""):
                raise CommandError(refusal(refused))
        if refused:
            self.stdout.write(refusal(refused))
        if Property.objects.filter(source="demo").exists():
            with track("ingest_listings", "ingest", day, allowed[0]):
                raise CommandError("В базе демо-данные, реальные с ними не смешиваются. "
                                   "Сначала удалите их: python manage.py seed_demo --clear --n 0")

        failed, suspicious = [], []
        for name in allowed:
            try:
                note = self._collect(name, day, options)
            except Exception as e:  # сбой одного источника не останавливает остальные
                failed.append(f"{name}: {e}")
                self.stderr.write(f"{name}: сбой: {e}")
            else:
                if note:
                    suspicious.append(note)
        if suspicious or failed:
            raise CommandError("; ".join(suspicious + failed))

    def _collect(self, name, day, options):
        module = MODULES[name]
        deals = ["sale", "rent"] if options["deal"] == "all" else [options["deal"]]
        ptypes = ["apartment", "house"] if options["ptype"] == "all" else [options["ptype"]]
        sections = [(d, t) for d in deals for t in ptypes if (d, t) in module.SECTIONS]
        with track("ingest_listings", "ingest", day, name) as run:
            if not sections:
                run.message = f"Для {name} нет проверенного раздела с такими условиями"
                return None
            fetcher = base.Fetcher()
            records = {}
            for deal, ptype in sections:
                for payload in module.iter_payloads(deal, ptype, options["pages"], fetcher, options["first_page"]):
                    external_id = payload.get("id")
                    if external_id is not None:
                        records[str(external_id)] = {"external_id": str(external_id), "payload": base.scrub(payload)}
            run.rows = len(records)

            before = (PipelineRun.objects.filter(task="ingest", source=name, status="success", rows__gt=0)
                      .exclude(pk=run.pk).order_by("-finished_at").first())
            if before and run.rows < settings.INGEST_MIN_RATIO * before.rows:
                # Поток останавливается, но ответ не теряется: отдельный файл очистка не читает.
                lake.write_bronze(name, day, list(records.values()), part="suspicious")
                run.status = "suspicious"
                run.message = (f"Получено {run.rows} записей, в прошлый раз {before.rows}: "
                               f"меньше {settings.INGEST_MIN_RATIO:.0%}, поток остановлен")
                return f"{name}: {run.message}"

            # За один день разделы можно собирать по очереди: прежние записи этой даты сохраняются.
            merged = {r["external_id"]: r for r in lake.read_bronze(name, day)}
            merged.update(records)
            lake.write_bronze(name, day, list(merged.values()))
            run.message = f"Разделы: {', '.join(f'{d}/{t}' for d, t in sections)}"
        self.stdout.write(f"{name}: {run.rows} записей за {day}")
        return None
