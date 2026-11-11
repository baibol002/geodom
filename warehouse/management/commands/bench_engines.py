import json
import os
import time

import numpy as np
import pandas as pd
from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from warehouse.engine import spark_session
from warehouse.marts import hex_prices, prepare

NOTE = "синтетическая нагрузка: случайные данные в формате silver, не рынок"


def synthetic_silver(rows, seed=7):
    """Случайная выборка в формате silver. Соты вложены, как настоящие: 2000 r9, 286 r8, 41 r7."""
    rng = np.random.default_rng(seed)
    r9 = rng.integers(0, 2000, rows)
    area = rng.lognormal(4.1, 0.4, rows)
    ppm2 = rng.lognormal(7.1, 0.35, rows)
    empty = np.full(rows, None)
    return pd.DataFrame({
        "property_id": np.arange(1, rows + 1), "source": "bench", "external_id": np.arange(rows).astype(str),
        "city": settings.CITY_NAME, "deal_type": rng.choice(["sale", "rent"], rows, p=[0.8, 0.2]),
        "property_type": rng.choice(["apartment", "house", "commercial"], rows, p=[0.8, 0.15, 0.05]),
        "rooms": rng.integers(1, 7, rows), "floor": rng.integers(1, 17, rows), "floors_total": 16,
        "condition": "unknown", "material": "unknown", "builder": "", "complex_name": "",
        "price_usd": ppm2 * area, "area": area, "price_per_m2": ppm2, "district": "", "lat": empty, "lng": empty,
        "geo_precision": "exact", "hex_r7": (r9 // 49).astype(str), "hex_r8": (r9 // 7).astype(str),
        "hex_r9": r9.astype(str), "is_outlier": False, "geo_suspect": False, "duplicate_of_id": empty,
        "published_at": empty, "first_seen_at": empty})


class Command(BaseCommand):
    help = "Сравнить время агрегации на pandas и Spark на синтетической нагрузке"

    def add_arguments(self, parser):
        parser.add_argument("--rows", default="100000,1000000", help="размеры выборки через запятую")

    def handle(self, *args, **options):
        cores = os.cpu_count()
        results = []
        spark_error = self._start_spark()
        for rows in [int(x) for x in options["rows"].split(",")]:
            clean = prepare(synthetic_silver(rows))
            for engine in ("pandas", "spark"):
                result = {"rows": rows, "engine": engine, "seconds": None, "groups": None, "cores": cores,
                          "date": timezone.localdate().isoformat(), "error": None}
                if engine == "spark" and spark_error:
                    result["error"] = spark_error
                else:
                    try:
                        started = time.perf_counter()
                        result["groups"] = len(hex_prices(clean, engine))
                        result["seconds"] = round(time.perf_counter() - started, 2)
                    except Exception as e:
                        result["error"] = f"{type(e).__name__}: {e}"[:1000]
                results.append(result)
                self.stdout.write(f"{rows} строк, {engine}: {result['seconds'] or result['error']}")
        if not spark_error:
            spark_session().stop()
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        path = settings.DATA_DIR / "bench.json"
        path.write_text(json.dumps({"note": NOTE, "results": results}, ensure_ascii=False, indent=1), encoding="utf-8")
        self.stdout.write(f"Результат: {path}")

    def _start_spark(self):
        """Запуск Spark не входит в замер: сессия поднимается один раз за весь сравнительный прогон."""
        try:
            spark_session()
        except Exception as e:
            return f"{type(e).__name__}: {e}"[:1000]
        return None
