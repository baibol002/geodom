from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from realty.scrapers import base, house

# Состояние на house.kg → класс нейросети. «Не достроено» ближе всего к черновой отделке.
CLASSES = {"pso": "pso", "unfinished": "pso", "average": "average", "good": "good", "euro": "euro"}


def image_urls(payload):
    out = []
    for item in payload.get("images") or []:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            url = item.get("big") or item.get("original") or item.get("original_url") or item.get("url") or item.get("src")
            if url:
                out.append(url)
    return out


class Command(BaseCommand):
    help = ("Скачать фото квартир с house.kg вместе с полем «Состояние» для обучения нейросети. "
            "Работает только при GEODOM_SOURCES с house: соглашение сайта запрещает автосбор без разрешения")

    def add_arguments(self, parser):
        parser.add_argument("--pages", type=int, default=5)
        parser.add_argument("--first-page", type=int, default=1)
        parser.add_argument("--per-listing", type=int, default=3)

    def handle(self, *args, **options):
        if "house" not in settings.ENABLED_SOURCES:
            raise CommandError("Сбор с house.kg выключен. Соглашение сайта (п. 12.3, 14.1) запрещает автоматический сбор "
                               "без письменного разрешения; когда оно есть, задайте GEODOM_SOURCES=house.")
        out = settings.CNN_DATASET
        fetcher = base.Fetcher()
        saved, counts = 0, {}
        for payload in house.iter_payloads("sale", "apartment", options["pages"], fetcher, first_page=options["first_page"]):
            label = CLASSES.get(house.CONDITIONS.get(payload.get("condition")))
            if label is None:
                continue
            folder = out / label
            folder.mkdir(parents=True, exist_ok=True)
            for i, url in enumerate(image_urls(payload)[:options["per_listing"]]):
                path = folder / f"{payload['id']}_{i}.jpg"
                if path.exists():
                    continue
                path.write_bytes(fetcher.get(url).content)
                saved += 1
                counts[label] = counts.get(label, 0) + 1
        self.stdout.write(f"Сохранено фото: {saved} в {out}. По классам: {counts}. "
                          "Заархивируйте папку и загрузите в ноутбук notebooks/train_renovation_cnn.ipynb.")
