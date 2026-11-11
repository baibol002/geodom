"""Открытый датасет rshrott/renovation (Hugging Face) в папки наших классов.

В датасете оценка ремонта по шкале Very Poor … Exceptional. Переводим в четыре класса GeoDom,
«Not Applicable» (фасады, дворы) не берём. Фото уменьшаем до 320 px по короткой стороне: обучение
идёт на 224 px, а датасет худеет с 9 ГБ до сотен мегабайт. Одинаковые фото отбрасываем по хешу.
"""
import hashlib
import io
import zipfile
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

GRADES = {"Very Poor": "pso", "Poor": "pso", "Fair": "average", "Good": "good",
          "Great": "euro", "Excellent": "euro", "Exceptional": "euro"}
SIDE = 320
PICTURES = (".jpg", ".jpeg", ".png", ".webp")


class Command(BaseCommand):
    help = "Разложить архивы датасета ремонта по классам pso/average/good/euro"

    def add_arguments(self, parser):
        parser.add_argument("zips", type=Path, help="папка с Poor.zip, Fair.zip и т. д.")
        parser.add_argument("--out", type=Path, default=None, help="по умолчанию CNN_DATASET из настроек")

    def handle(self, *args, **options):
        from PIL import Image, UnidentifiedImageError
        out = Path(options["out"]) if options["out"] else settings.CNN_DATASET
        archives = [(options["zips"] / f"{grade}.zip", label) for grade, label in GRADES.items()]
        if not any(path.exists() for path, _ in archives):
            raise CommandError(f"В {options['zips']} нет архивов датасета")
        seen = {p.stem for p in out.glob("*/*.jpg")}
        for path, label in archives:
            if not path.exists():
                self.stdout.write(f"{path.name}: нет, пропускаю")
                continue
            (out / label).mkdir(parents=True, exist_ok=True)
            added = broken = 0
            with zipfile.ZipFile(path) as archive:
                for entry in archive.infolist():
                    if entry.is_dir() or not entry.filename.lower().endswith(PICTURES):
                        continue
                    data = archive.read(entry)
                    key = hashlib.md5(data).hexdigest()[:16]
                    if key in seen:
                        continue
                    try:
                        picture = Image.open(io.BytesIO(data)).convert("RGB")
                    except (UnidentifiedImageError, OSError):
                        broken += 1
                        continue
                    picture.thumbnail((SIDE * 4, SIDE * 4))
                    scale = SIDE / min(picture.size)
                    if scale < 1:
                        picture = picture.resize((round(picture.width * scale), round(picture.height * scale)), Image.LANCZOS)
                    picture.save(out / label / f"{key}.jpg", "JPEG", quality=90)
                    seen.add(key)
                    added += 1
            self.stdout.write(f"{path.name} → {label}: {added} фото, битых {broken}")
        for label in sorted({*GRADES.values()}):
            self.stdout.write(f"  {label}: {len(list((out / label).glob('*.jpg')))}")
