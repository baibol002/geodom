"""Озеро данных: bronze и silver в Parquet. Корень — папка LAKE_ROOT."""
import json
import os
from datetime import date, datetime, timezone

import pandas as pd
from django.conf import settings


def _path(layer, day, source=None, part="data"):
    bits = [settings.LAKE_ROOT.rstrip("/"), layer]
    if source:
        bits.append(f"source={source}")
    bits += [f"date={day:%Y-%m-%d}", f"{part}.parquet"]
    return "/".join(bits)


def _write(df, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    df.to_parquet(path, index=False)


def _read(path):
    try:
        return pd.read_parquet(path)
    except FileNotFoundError:
        return pd.DataFrame()


def write_bronze(source, day, records, part="data"):
    """records: [{"external_id": ..., "payload": dict}]. Повторная запись за ту же дату заменяет файл."""
    now = datetime.now(timezone.utc).isoformat()
    df = pd.DataFrame([{"source": source, "external_id": str(r["external_id"]), "fetched_at": now,
                        "payload": json.dumps(r["payload"], ensure_ascii=False)} for r in records],
                      columns=["source", "external_id", "fetched_at", "payload"])
    _write(df, _path("bronze", day, source, part))
    return len(df)


def read_bronze(source, day, part="data"):
    """Вернуть [{"external_id", "fetched_at", "payload": dict}] за дату."""
    df = _read(_path("bronze", day, source, part))
    return [{"external_id": r.external_id, "fetched_at": r.fetched_at, "payload": json.loads(r.payload)}
            for r in df.itertuples()]


def write_silver(day, df):
    _write(df, _path("silver", day))
    return len(df)


def read_silver(day):
    return _read(_path("silver", day))


def bronze_days(source):
    """Даты, за которые есть bronze у источника (только для локальной папки и MinIO через s3fs)."""
    root = f"{settings.LAKE_ROOT.rstrip('/')}/bronze/source={source}"
    names = os.listdir(root) if os.path.isdir(root) else []
    return sorted(date.fromisoformat(n.split("=", 1)[1]) for n in names if n.startswith("date="))
