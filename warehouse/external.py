"""Внешние ряды (разделы 5 и 7 ТЗ): курс Нацбанка по сети, ставки и материалы из ручных CSV.

Пустой CSV означает, что ряда нет: значения здесь не подбираются и не выдумываются.
"""
import csv
import io
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime

import requests
from django.conf import settings

from . import lake
from .marts import dim_date
from .models import DimMaterial, FactMacro, FactMaterialPrice
from .runlog import track

NBKR_URL = "https://www.nbkr.kg/XML/daily.xml"
RATES_CSV = settings.DATA_DIR / "rates.csv"  # загружается администратором на странице «Управление»
MATERIALS_CSV = settings.DATA_DIR / "materials.csv"
RATES_COLUMNS = ["date", "policy_rate", "mortgage_rate"]
MATERIALS_COLUMNS = ["date", "material", "price_kgs", "unit", "source"]
MATERIALS = {"brick": ("Кирпич", "шт"), "concrete": ("Бетон", "м³"), "rebar": ("Арматура", "т"),
             "cement": ("Цемент", "т"), "build_index": ("Индекс цен на строительство", "индекс")}


def parse_nbkr(xml_bytes):
    """Разобрать daily.xml Нацбанка: {"date": дата курса, "usd_kgs": сомов за 1 доллар}."""
    try:
        root = ET.fromstring(xml_bytes)
        day = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
        usd = root.find("Currency[@ISOCode='USD']")
        value = float(usd.findtext("Value").replace(",", ".")) / float(usd.findtext("Nominal").replace(",", "."))
    except (ET.ParseError, KeyError, AttributeError, ValueError, ZeroDivisionError) as e:
        raise ValueError(f"Ответ Нацбанка не разобран: {e}") from e
    return {"date": day, "usd_kgs": value}


def _table(text, name, columns):
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header != columns:
        raise ValueError(f"{name}: ожидаются столбцы через запятую {','.join(columns)}, в файле {header}")
    for number, row in enumerate(reader, start=2):
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != len(columns):
            raise ValueError(f"{name}, строка {number}: нужно {len(columns)} значений, в строке {len(row)}")
        yield number, {c: v.strip() for c, v in zip(columns, row)}


def _date(value, name, number):
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{name}, строка {number}: дата «{value}» не в формате ГГГГ-ММ-ДД") from None


def _number(value, name, number, column, required=True):
    if not value and not required:
        return None
    try:
        parsed = float(value)
    except ValueError:
        raise ValueError(f"{name}, строка {number}: {column} «{value}» не число") from None
    if not 0 <= parsed < float("inf"):
        raise ValueError(f"{name}, строка {number}: {column} «{value}» вне допустимых значений")
    return parsed


def parse_rates(text, name="rates.csv"):
    """Строки ставок: date, policy_rate, mortgage_rate. Ставку, которой нет, оставляют пустой."""
    rows, seen = [], set()
    for number, r in _table(text, name, RATES_COLUMNS):
        day = _date(r["date"], name, number)
        if day in seen:
            raise ValueError(f"{name}, строка {number}: дата {day} уже была выше")
        seen.add(day)
        rows.append({"date": day, "policy_rate": _number(r["policy_rate"], name, number, "policy_rate", False),
                     "mortgage_rate": _number(r["mortgage_rate"], name, number, "mortgage_rate", False)})
    return rows


def parse_materials(text, name="materials.csv"):
    """Строки материалов: date, material (код или название из MATERIALS), price_kgs, unit, source."""
    aliases = {code: code for code in MATERIALS} | {v[0].lower(): code for code, v in MATERIALS.items()}
    aliases["индекс строительства"] = "build_index"
    rows, seen = [], set()
    for number, r in _table(text, name, MATERIALS_COLUMNS):
        day = _date(r["date"], name, number)
        code = aliases.get(r["material"].lower())
        if code is None:
            raise ValueError(f"{name}, строка {number}: материал «{r['material']}» не из списка "
                             f"{', '.join(MATERIALS)}")
        if (day, code) in seen:
            raise ValueError(f"{name}, строка {number}: {code} за {day} уже был выше")
        seen.add((day, code))
        rows.append({"date": day, "material": code, "price_kgs": _number(r["price_kgs"], name, number, "price_kgs"),
                     "unit": r["unit"] or MATERIALS[code][1], "source": r["source"]})
    return rows


def ensure_materials():
    for code, (name, unit) in MATERIALS.items():
        DimMaterial.objects.update_or_create(code=code, defaults={"name": name, "unit": unit})


def _fetch(url):
    for attempt in range(3):
        try:
            response = requests.get(url, headers={"User-Agent": settings.PROJECT_UA}, timeout=20)
            response.raise_for_status()
            return response.content
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def _read(path):
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""
    except UnicodeDecodeError:
        raise ValueError(f"{path.name}: сохраните файл в кодировке UTF-8") from None


def load_usd(day, run):
    """Курс пишется на дату из самого файла: Нацбанк вечером уже публикует курс завтрашнего дня.

    Пока в базе демонстрационный ряд, настоящий курс остаётся только в bronze: ряды не смешиваются,
    а автоматический шаг не должен сносить демо. Команда seed_demo --clear убирает демо-ряд.
    """
    raw = _fetch(NBKR_URL)
    lake.write_bronze("nbkr", day, [{"external_id": "daily",
                                     "payload": {"url": NBKR_URL, "xml": raw.decode("cp1251", "replace")}}])
    parsed = parse_nbkr(raw)
    run.rows, run.message = 1, f"{parsed['usd_kgs']:.4f} сома за доллар на {parsed['date']:%d.%m.%Y}"
    if FactMacro.objects.filter(source="demo").exists():
        run.message += "; в базе демо-ряд, курс сохранён только в bronze"
        return
    FactMacro.objects.update_or_create(date=dim_date(parsed["date"]), defaults={"usd_kgs": parsed["usd_kgs"]})


def load_rates(day, run, path=RATES_CSV):
    text = _read(path)
    rows = parse_rates(text, path.name) if text else []
    if not rows:
        run.message = "Ставки не загружены"
        return
    lake.write_bronze("rates", day, [{"external_id": str(r["date"]), "payload": {**r, "date": str(r["date"])}}
                                     for r in rows])
    # Файл заполняют руками, это осознанная замена: настоящий ряд вытесняет демонстрационный целиком.
    FactMacro.objects.filter(source="demo").delete()
    for r in rows:
        given = {k: r[k] for k in ("policy_rate", "mortgage_rate") if r[k] is not None}
        FactMacro.objects.update_or_create(date=dim_date(r["date"]), defaults=given)
    run.rows = len(rows)


def load_materials(day, run, path=MATERIALS_CSV):
    ensure_materials()
    text = _read(path)
    rows = parse_materials(text, path.name) if text else []
    if not rows:
        run.message = "Цены на материалы не загружены"
        return
    lake.write_bronze("materials", day, [{"external_id": f"{r['date']}:{r['material']}",
                                          "payload": {**r, "date": str(r["date"])}} for r in rows])
    materials = {m.code: m for m in DimMaterial.objects.all()}
    # Как и у ставок: настоящий ряд материала вытесняет его демонстрационный ряд целиком.
    FactMaterialPrice.objects.filter(source="demo", material__code__in={r["material"] for r in rows}).delete()
    for r in rows:
        FactMaterialPrice.objects.update_or_create(
            date=dim_date(r["date"]), material=materials[r["material"]],
            defaults={"price_kgs": r["price_kgs"], "unit": r["unit"], "source": r["source"]})
    run.rows = len(rows)


SERIES = [("usd_kgs", "nbkr", load_usd), ("rates", "rates", load_rates), ("materials", "materials", load_materials)]


def load_all(day, series=SERIES):
    """Загрузить все ряды. Сбой одного не мешает другим. Возвращает {имя ряда: текст ошибки} для упавших."""
    failed = {}
    for name, source, load in series:
        try:
            with track("external_data", name, day, source) as run:
                load(day, run)
        except Exception as e:
            failed[name] = str(e)
    return failed
