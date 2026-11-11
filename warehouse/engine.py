"""Функции над таблицей (раздел 7 ТЗ): одна pandas-функция, два движка. Выбор движка: settings.ETL_ENGINE.

Функции групп лежат здесь, а не в marts.py: воркер Spark импортирует модуль функции, а marts тянет модели Django.
"""
import os
import sys

import numpy as np
import pandas as pd
from django.conf import settings


def price_stats(g):
    """Показатели цены за м² группы: основа fact_hex_price_daily."""
    ppm2 = g["price_per_m2"].to_numpy(float)
    p25, median, p75 = np.percentile(ppm2, [25, 50, 75])
    return {"count": len(ppm2), "median_ppm2": float(median), "p25": float(p25), "p75": float(p75),
            "mean_ppm2": float(ppm2.mean()), "median_area": float(np.median(g["area"].to_numpy(float))),
            "median_price": float(np.median(g["price_usd"].to_numpy(float)))}


def district_stats(g):
    """То же и доля выгодных: цена ниже оценки модели на 8% и более, среди объявлений с оценкой."""
    diff = g["est_diff_pct"].to_numpy(float)
    diff = diff[~np.isnan(diff)]
    return {**price_stats(g), "bargain_share": float((diff <= -8).mean() * 100) if len(diff) else float("nan")}


def monthly_stats(g):
    ppm2 = g["price_per_m2"].to_numpy(float)
    p25, median, p75 = np.percentile(ppm2, [25, 50, 75])
    return {"count": len(ppm2), "median_ppm2": float(median), "p25": float(p25), "p75": float(p75)}


def spark_session():
    from pyspark.sql import SparkSession
    # Воркеру нужен тот же Python, что у драйвера, и папка проекта в пути: иначе он не найдёт warehouse.engine.
    os.environ["PYSPARK_PYTHON"] = os.environ["PYSPARK_DRIVER_PYTHON"] = sys.executable
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(settings.BASE_DIR), os.environ.get("PYTHONPATH")]))
    return (SparkSession.builder.master("local[*]").appName("geodom")
            .config("spark.sql.execution.arrow.pyspark.enabled", "true")
            .config("spark.sql.shuffle.partitions", str(os.cpu_count()))
            .config("spark.driver.memory", "4g")
            .getOrCreate())


def group_apply(df, keys, fn, schema, engine=None):
    """Применить fn к каждой группе df по keys и вернуть таблицу результата.

    fn(группа: DataFrame) -> dict: одна строка результата без ключей, ключи дописываются сами.
    schema: схема результата в синтаксисе Spark, например "district string, count long, median_ppm2 double";
    она задаёт столбцы и их порядок. Строки результата отсортированы по keys, поэтому движки дают одну таблицу.
    """
    names = [part.split()[0] for part in schema.split(",")]
    if df.empty:
        return pd.DataFrame(columns=names)
    engine = engine or settings.ETL_ENGINE
    if engine == "pandas":
        groups = df.groupby(keys, sort=False, dropna=False)
        rows = [{**dict(zip(keys, key)), **fn(g)} for key, g in groups]
        out = pd.DataFrame(rows, columns=names)
    elif engine == "spark":
        def one_group(g):
            return pd.DataFrame([{**{k: g[k].iloc[0] for k in keys}, **fn(g)}], columns=names)
        out = spark_session().createDataFrame(df).groupBy(*keys).applyInPandas(one_group, schema).toPandas()
    else:
        raise ValueError(f"Неизвестный движок ETL: {engine}")
    return out.sort_values(keys, ignore_index=True)
