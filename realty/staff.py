"""Пополнение базы администратором. Всё идёт тем же путём, что и сбор с сайтов: bronze, единый валидатор, Property."""
import csv
import io
import threading
from datetime import datetime
from uuid import uuid4

from django import forms
from django.db import connections
from django.utils import timezone

from warehouse import lake
from warehouse.models import PipelineRun
from warehouse.runlog import track

from . import cleaning, jobs, normalize, validator
from .models import District, ListingFix, Property, RejectedListing
from .scrapers.base import RawListing, parse_plain

FIXABLE = ["no_house_number", "no_address", "unparsed_address", "placeholder_coords"]
CSV_COLUMNS = {"сделка": "deal", "тип": "ptype", "улица": "street", "дом": "house", "район": "district", "цена": "price",
               "валюта": "currency", "площадь": "area", "комнат": "rooms", "этаж": "floor", "этажей": "floors_total",
               "ремонт": "condition", "материал": "material", "год": "year_built", "широта": "lat", "долгота": "lng",
               "ссылка": "url", "дата": "published", "описание": "description"}
DEALS = {"продажа": "sale", "аренда": "rent", "sale": "sale", "rent": "rent"}
TYPES = {"квартира": "apartment", "дом": "house", "коммерция": "commercial",
         "apartment": "apartment", "house": "house", "commercial": "commercial"}


class ListingForm(forms.Form):
    deal = forms.ChoiceField(label="Сделка", choices=Property.DEALS)
    ptype = forms.ChoiceField(label="Тип", choices=Property.TYPES)
    street = forms.CharField(label="Улица", max_length=160)
    house = forms.CharField(label="Номер дома", max_length=30)
    price = forms.FloatField(label="Цена", min_value=1)
    currency = forms.ChoiceField(label="Валюта", choices=[("USD", "доллары"), ("KGS", "сомы")])
    area = forms.FloatField(label="Площадь, м²", min_value=1)
    rooms = forms.IntegerField(label="Комнат", required=False, min_value=0, max_value=50)
    floor = forms.IntegerField(label="Этаж", required=False)
    floors_total = forms.IntegerField(label="Этажей в доме", required=False, min_value=1)
    condition = forms.ChoiceField(label="Ремонт", choices=Property.CONDITIONS, initial="unknown")
    material = forms.ChoiceField(label="Материал дома", choices=Property.MATERIALS, initial="unknown")
    year_built = forms.IntegerField(label="Год постройки", required=False)
    district = forms.CharField(label="Район, если известен", required=False, max_length=80)
    complex_name = forms.CharField(label="Жилой комплекс", required=False, max_length=120)
    published = forms.DateField(label="Дата публикации", required=False, input_formats=["%Y-%m-%d", "%d.%m.%Y"],
                                widget=forms.DateInput(attrs={"type": "date"}))
    url = forms.URLField(label="Ссылка на оригинал", required=False, assume_scheme="https")
    description = forms.CharField(label="Описание", required=False, widget=forms.Textarea(attrs={"rows": 3}))
    lat = forms.FloatField(required=False, widget=forms.HiddenInput)
    lng = forms.FloatField(required=False, widget=forms.HiddenInput)


class FixForm(forms.Form):
    street = forms.CharField(label="Улица", max_length=160)
    house = forms.CharField(label="Номер дома", max_length=30)
    lat = forms.FloatField(required=False, widget=forms.HiddenInput)
    lng = forms.FloatField(required=False, widget=forms.HiddenInput)


def _title(data):
    rooms = f"{data['rooms']}-комн. " if data.get("rooms") else ""
    kind = dict(Property.TYPES).get(data["ptype"], "").lower()
    return f"{rooms}{kind}, {data['street']} {data['house']}"


def payload_from(data, source="manual"):
    """Запись в формате RawListing: такой же, как у остальных источников после разбора."""
    published = data.get("published") or timezone.localdate()
    prefix = "u" if source == "user" else "m"
    return {"source": source, "external_id": data.get("external_id") or prefix + uuid4().hex[:15],
            "url": data.get("url") or "", "title": _title(data), "description": data.get("description") or "",
            "deal_type": data["deal"], "property_type": data["ptype"], "price": data["price"],
            "currency": data.get("currency") or "USD", "area": data["area"], "rooms": data.get("rooms"),
            "floor": data.get("floor"), "floors_total": data.get("floors_total"),
            "condition": data.get("condition") or "unknown", "material": data.get("material") or "unknown",
            "complex_name": data.get("complex_name") or "", "year_built": data.get("year_built"),
            "district_raw": data.get("district") or "", "address_raw": data["street"], "house_number_raw": data["house"],
            "lat": data.get("lat"), "lng": data.get("lng"), "published_at": f"{published.isoformat()}T12:00:00"}


def _to_bronze(payloads, day, source="manual"):
    merged = {r["external_id"]: r for r in lake.read_bronze(source, day)}
    merged.update({p["external_id"]: {"external_id": p["external_id"], "payload": p} for p in payloads})
    lake.write_bronze(source, day, list(merged.values()))


def add_listing(data):
    """Вернуть (объявление или None, причина отказа). Отказ сразу виден в форме, в базу ничего не пишется."""
    payload = payload_from(data)
    day = timezone.localdate()
    decision = validator.validate(parse_plain(payload), day=day, network=True)
    if decision.status == "rejected":
        return None, decision.detail
    _to_bronze([payload], day)
    cleaning.clean_day(day, sources=["manual"], only={payload["external_id"]})
    jobs.refresh()
    return Property.objects.get(source="manual", external_id=payload["external_id"]), ""


def _number(text):
    return normalize.parse_number(text) if str(text or "").strip() else None


def _integer(text):
    return normalize.parse_int(text) if str(text or "").strip() else None


def parse_table(raw):
    """Строки из CSV (разделитель ; или запятая, UTF-8 или Windows-1251). Вернуть (строки, ошибки разбора)."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1251", errors="replace")
    first = text.split("\n", 1)[0]
    reader = csv.DictReader(io.StringIO(text), delimiter=";" if first.count(";") >= first.count(",") else ",")
    columns = {(name or "").strip().lower(): name for name in reader.fieldnames or []}
    missing = [c for c in ("сделка", "тип", "улица", "дом", "цена", "площадь") if c not in columns]
    if missing:
        return [], [f"В таблице нет столбцов: {', '.join(missing)}"]
    rows, errors = [], []
    for number, row in enumerate(reader, start=2):
        values = {key: (row.get(columns[title]) or "").strip() for title, key in CSV_COLUMNS.items() if title in columns}
        deal, ptype = DEALS.get(values["deal"].lower()), TYPES.get(values["ptype"].lower())
        price, area = _number(values["price"]), _number(values["area"])
        if not deal or not ptype or not price or not area:
            errors.append(f"Строка {number}: нужны сделка (продажа или аренда), тип, цена и площадь")
            continue
        published = None
        if values.get("published"):
            for pattern in ("%Y-%m-%d", "%d.%m.%Y"):
                try:
                    published = datetime.strptime(values["published"], pattern).date()
                except ValueError:
                    continue
        rows.append({**values, "deal": deal, "ptype": ptype, "price": price, "area": area, "published": published,
                     "rooms": _integer(values.get("rooms")), "floor": _integer(values.get("floor")),
                     "floors_total": _integer(values.get("floors_total")), "year_built": _integer(values.get("year_built")),
                     "lat": _number(values.get("lat")), "lng": _number(values.get("lng"))})
    return rows, errors


def _import_rows(rows, errors, day):
    try:
        with track("manual_import", "import", day) as run:
            payloads = [payload_from(row) for row in rows]
            ids = {p["external_id"] for p in payloads}
            if payloads:
                _to_bronze(payloads, day)
                cleaning.clean_day(day, sources=["manual"], only=ids)
            accepted = Property.objects.filter(source="manual", external_id__in=ids).count()
            rejected = RejectedListing.objects.filter(source="manual", seen_on=day, external_id__in=ids)
            run.rows = accepted
            lines = [f"Принято {accepted} из {len(rows) + len(errors)}."] + errors
            lines += [f"Не принято: {r.address_raw or 'без адреса'}: {r.detail}" for r in rejected[:30]]
            run.message = "\n".join(lines)[:1900]
        if accepted:
            jobs.refresh()
    finally:
        connections.close_all()


def start_import(rows, errors):
    day = timezone.localdate()
    threading.Thread(target=_import_rows, args=(rows, errors, day), daemon=True).start()


def last_import():
    return PipelineRun.objects.filter(dag="manual_import").order_by("-started_at").first()


def bronze_record(rejected):
    """Объявление, как его разобрал парсер: для формы правки. None, если сырой записи уже нет."""
    for record in lake.read_bronze(rejected.source, rejected.seen_on):
        if str(record["external_id"]) == rejected.external_id:
            try:
                return cleaning.PARSERS[rejected.source](record["payload"])
            except (KeyError, TypeError, ValueError, AttributeError):
                return None
    return None


def records_by_id(rows):
    """Разобранные записи для страницы журнала: один файл bronze читается один раз."""
    wanted = {}
    for row in rows:
        wanted.setdefault((row.source, row.seen_on), set()).add(row.external_id)
    found = {}
    for (source, day), ids in wanted.items():
        for record in lake.read_bronze(source, day):
            if str(record["external_id"]) in ids:
                try:
                    found[(source, str(record["external_id"]))] = cleaning.PARSERS[source](record["payload"])
                except (KeyError, TypeError, ValueError, AttributeError):
                    found[(source, str(record["external_id"]))] = RawListing(source=source, external_id=str(record["external_id"]))
    return found


def apply_fix(rejected, data, user):
    """Сохранить правку и прогнать запись через валидатор. Вернуть (объявление или None, новая причина отказа)."""
    ListingFix.objects.update_or_create(source=rejected.source, external_id=rejected.external_id, defaults={
        "street": data["street"], "house": data["house"], "lat": data.get("lat"), "lng": data.get("lng"), "created_by": user})
    source, external_id, day = rejected.source, rejected.external_id, rejected.seen_on
    cleaning.clean_day(day, sources=[source], only={external_id})
    prop = Property.objects.filter(source=source, external_id=external_id, is_active=True).first()
    if prop is None:
        again = RejectedListing.objects.filter(source=source, external_id=external_id, seen_on=day).first()
        return None, again.detail if again else "Запись не принята"
    jobs.refresh()
    return prop, ""


def districts():
    return list(District.objects.order_by("name").values_list("name", flat=True))
