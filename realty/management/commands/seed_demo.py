"""Демо-режим (раздел 10 ТЗ): вымышленные объявления идут тем же путём, что и настоящие: bronze, валидатор, Property.

Улицы настоящие, номера домов, цены, застройщики, ЖК и телефоны вымышленные. Всё лежит под source="demo",
а сайт показывает полосу про демо. Адреса GeoCache живут в отдельном пространстве "demo|" и к настоящим не попадают.
"""
import hashlib
import io
import math
import os
import random
import shutil
from datetime import date, timedelta

from django.conf import settings
from django.core.management import call_command, get_commands
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from realty import geo, normalize
from realty.models import GeoCache, Property, RejectedListing, ReviewItem
from realty.validator import usd_rate
from warehouse import lake
from warehouse.external import MATERIALS, ensure_materials
from warehouse.marts import dim_date
from warehouse.models import (DimMaterial, FactDistrictPriceDaily, FactForecast, FactHexPriceDaily, FactListingSnapshot,
                              FactMacro, FactMaterialPrice, FactMonthlyPrice, PipelineRun, QualityDaily)
from warehouse.runlog import track

# Доля принятых записей в bronze при долях из TRAPS: по ней считается размер снимка, чтобы активных было около n.
ACCEPTED_SHARE = 0.75
START_SHARE = 0.40  # в начале истории рынок меньше, чем в конце
PRICE_BASE = 1150  # USD за м² в начале истории до всех поправок

# Ловушки, которые должны быть видны на дашборде качества. Значение — доля в потоке новых объявлений.
TRAPS = {
    # без номера дома или только с районом: 18% всего потока
    "no_house": 0.09, "only_district": 0.05, "landmark": 0.02, "empty_address": 0.02,
    # остальные причины отказа
    "unparsed": 0.01, "placeholder": 0.015, "no_coords": 0.005, "city_center": 0.007, "outside": 0.01,
    "price_range": 0.01, "no_price": 0.007, "area_range": 0.003, "currency": 0.007, "broken": 0.002, "mismatch": 0.01,
    # принимаются, но с особенностью
    "outlier": 0.015, "cluster": 0.015, "unknown_district": 0.01, "swapped": 0.005, "verified": 0.03,
    "geocoded": 0.003, "twin": 0.04, "disputed_twin": 0.012, "republished": 0.008,
}
NO_HOUSE_NAMES = ["Киевская", "ул. Токтогула", "ахунбаева", "Байтик Баатыра (недалеко от Южных ворот)", "Манаса"]
LANDMARK_ADDRESSES = ["рядом с Вефой", "возле Азия Молла", "напротив Дворца спорта", "Ошский рынок", "в районе ЦУМа"]
UNPARSED = ["с. Демо-Сай, контур 7", "Чуйская область, Аламудунский район", "п. Вымышленный, участок 12"]
OUTSIDE_POINTS = [(42.83, 74.88), (42.49, 78.39), (41.43, 75.99), (43.06, 74.47)]  # другие города и сёла
UNKNOWN_DISTRICTS = ["Новый квартал-7", "Сары-Булак массив", "Южный посёлок-3", "Тынчтык-Сай", "Кызыл-Булак ж/м"]
AGENT_PHONES = 300  # у риелторов один телефон на много объявлений

# Вес района в потоке и множитель цены. Вымышленная модель рынка, настоящие цены не использовались.
MARKET = {
    "Центр": (0.12, 1.42), "Золотой квадрат": (0.05, 1.70), "Юг-2": (0.08, 1.22), "Восток-5": (0.08, 0.98),
    "Джал": (0.10, 1.12), "Асанбай": (0.07, 1.20), "Тунгуч": (0.06, 0.88), "Кок-Жар": (0.05, 1.00),
    "Аламедин-1": (0.06, 0.85), "Арча-Бешик": (0.04, 0.78), "Ак-Орго": (0.03, 0.66), "Рабочий городок": (0.04, 0.90),
    "Токольдош": (0.03, 0.92), "Дордой": (0.02, 0.72), "Кызыл-Аскер": (0.03, 0.83), "Пишпек": (0.02, 0.80),
    "Учкун": (0.02, 0.86), "6 мкр": (0.03, 1.02), "8 мкр": (0.03, 1.05), "10 мкр": (0.03, 1.08),
}
STREETS_BY_DISTRICT = {
    "Центр": ["Чуй", "Токтогула", "Московская", "Киевская", "Абдрахманова", "Логвиненко", "Панфилова", "Боконбаева"],
    "Золотой квадрат": ["Киевская", "Токтогула", "Логвиненко", "Панфилова", "Манаса", "Боконбаева"],
    "Юг-2": ["Горького", "Юнусалиева", "Токомбаева", "Суюмбаева", "Гагарина"],
    "Восток-5": ["Токтоналиева", "Ахунбаева", "Токомбаева", "Кулатова"],
    "Джал": ["Айтматова", "Ахунбаева", "Юнусалиева", "Куттубаева"],
    "Асанбай": ["Токомбаева", "Суюмбаева", "Ден Сяопина", "Байтик Баатыра"],
    "Тунгуч": ["Ахунбаева", "Токтоналиева", "Горького"],
    "Кок-Жар": ["Юнусалиева", "Ден Сяопина", "Куттубаева"],
    "Аламедин-1": ["Жибек-Жолу", "Фрунзе", "Кулатова"],
    "Арча-Бешик": ["Жибек-Жолу", "Гагарина", "Фрунзе"],
    "Ак-Орго": ["Жибек-Жолу", "Гагарина"],
    "Рабочий городок": ["Фрунзе", "Московская", "Гагарина", "Токтогула"],
    "Токольдош": ["Манаса", "Киевская", "Московская"],
    "Дордой": ["Жибек-Жолу", "Гагарина"],
    "Кызыл-Аскер": ["Токтогула", "Кулатова", "Жибек-Жолу"],
    "Пишпек": ["Жибек-Жолу", "Фрунзе"],
    "Учкун": ["Жибек-Жолу", "Фрунзе", "Абдрахманова"],
    "6 мкр": ["Токомбаева", "Юнусалиева", "Байтик Баатыра"],
    "8 мкр": ["Токомбаева", "Суюмбаева", "Байтик Баатыра"],
    "10 мкр": ["Токомбаева", "Ден Сяопина", "Байтик Баатыра"],
}
# Застройщики и ЖК вымышленные: совпадение с настоящими компаниями случайно. Пометка «(демо)» видна на сайте.
BUILDERS = {"Арстан Курулуш (демо)": 1.10, "Кайын Строй (демо)": 1.04, "Нур Девелопмент (демо)": 1.07,
            "Тынчтык Групп (демо)": 0.97, "Жаны Уй (демо)": 0.93}
COMPLEXES = {"Арстан Курулуш (демо)": ["ЖК Арстан Парк (демо)", "ЖК Арстан Сити (демо)"],
             "Кайын Строй (демо)": ["ЖК Кайын (демо)"],
             "Нур Девелопмент (демо)": ["ЖК Нур Резиденс (демо)", "ЖК Нур Гарден (демо)"],
             "Тынчтык Групп (демо)": ["ЖК Тынчтык (демо)"], "Жаны Уй (демо)": ["ЖК Жаны Уй (демо)"]}
CONDITIONS = {"euro": (0.24, 1.12), "good": (0.30, 1.04), "average": (0.26, 0.95), "pso": (0.15, 0.90),
              "unfinished": (0.05, 0.82)}
MATERIAL_FACTOR = {"brick": 1.03, "panel": 0.92, "monolith": 1.08, "block": 0.90}
TYPE_FACTOR = {"apartment": 1.0, "house": 0.82, "commercial": 1.25}
DESCRIPTION = "Демонстрационное объявление: все данные вымышленные, сгенерированы для показа работы системы."
MATERIAL_LEVELS = {"brick": 14.0, "concrete": 5500.0, "rebar": 62000.0, "cement": 8200.0, "build_index": 100.0}


def month_shift(day, months):
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, min(day.day, 28))


def history_dates(today, months):
    """Ежемесячно, затем еженедельно 8 недель, затем ежедневно 3 дня; последняя дата сегодня."""
    daily = [today - timedelta(days=d) for d in (2, 1, 0)]
    weekly = [daily[0] - timedelta(days=7 * k) for k in range(8, 0, -1)]
    monthly = [month_shift(weekly[0], -k) for k in range(max(months - 2, 0), 0, -1)]
    return monthly + weekly + daily


def seed_external_series(first, today, rng):
    """Вымышленные ряды курса, ставок и материалов. Настоящие ряды никогда не затираются."""
    months = []
    cursor = month_shift(first.replace(day=1), -7)
    while cursor <= today:
        months.append(cursor)
        cursor = month_shift(cursor, 1)
    if not FactMacro.objects.exists():
        rows = []
        for i, month in enumerate(months):
            rows.append(FactMacro(date=dim_date(month), usd_kgs=round(84.5 + 0.11 * i + rng.gauss(0, 0.25), 4),
                                  policy_rate=round(9 + 2 * math.sin(i / 11), 2),
                                  mortgage_rate=round(14.5 - 0.05 * i + rng.gauss(0, 0.1), 2), source="demo"))
        FactMacro.objects.bulk_create(rows)
    if not FactMaterialPrice.objects.exists():
        ensure_materials()
        rows = []
        for code, level in MATERIAL_LEVELS.items():
            material = DimMaterial.objects.get(code=code)
            for i, month in enumerate(months):
                # Тренд и сезонность похожи на рынок жилья: на графике корреляции есть что показать.
                wave = 1 + 0.012 * math.sin(2 * math.pi * (i - 3) / 12) + rng.gauss(0, 0.004)
                price = level * math.exp(0.006 * i) * wave
                rows.append(FactMaterialPrice(date=dim_date(month), material=material, price_kgs=round(price, 2),
                                              unit=MATERIALS[code][1], source="demo"))
        FactMaterialPrice.objects.bulk_create(rows, batch_size=200)


def market_factor(deal, months_passed, month):
    """Тренд, сезонность и просадка в середине истории: прогнозу есть что проверять."""
    trend = 0.0075 if deal == "sale" else 0.005
    dip = -0.06 * math.exp(-((months_passed - 14) / 3) ** 2)
    return math.exp(trend * months_passed + dip) * (1 + 0.035 * math.sin(2 * math.pi * (month - 3) / 12))


class Generator:
    """Поток объявлений: здания, квартиры, цены и ловушки."""

    def __init__(self, rng, first_day):
        self.rng = rng
        self.first_day = first_day
        self.next_id = 1
        self.buildings = {name: [] for name in MARKET}
        self.used_addresses = set()
        self.geo_rows = {}
        self.clusters = []
        for name in rng.choices(list(MARKET), k=10):
            center = normalize.DISTRICTS[name]
            self.clusters.append((round(center["lat"] + rng.uniform(-0.006, 0.006), 4),
                                  round(center["lng"] + rng.uniform(-0.008, 0.008), 4)))
        self.trap_names = list(TRAPS)
        self.trap_weights = list(TRAPS.values())
        self.plain_weight = 1 - sum(self.trap_weights)

    def _building(self, district, fresh=False):
        rng = self.rng
        pool = self.buildings[district]
        if pool and not fresh and rng.random() < 0.45:
            return rng.choice(pool)
        while True:
            street = rng.choice(STREETS_BY_DISTRICT[district])
            number = str(rng.randint(1, 260))
            if rng.random() < 0.12:
                number += rng.choice(["а", "б", "/1", "/2"])
            if (street, number) not in self.used_addresses:
                self.used_addresses.add((street, number))
                break
        center = normalize.DISTRICTS[district]
        lat = min(max(center["lat"] + rng.gauss(0, 0.0045), settings.BBOX[0] + 0.002), settings.BBOX[1] - 0.002)
        lng = min(max(center["lng"] + rng.gauss(0, 0.006), settings.BBOX[2] + 0.002), settings.BBOX[3] - 0.002)
        material = rng.choices(list(MATERIAL_FACTOR), weights=[0.36, 0.27, 0.32, 0.05])[0]
        modern = material == "monolith" or (material == "brick" and rng.random() < 0.5)
        builder = rng.choice(list(BUILDERS)) if modern and rng.random() < 0.6 else ""
        building = {
            "street": street, "number": number, "lat": round(lat, 5), "lng": round(lng, 5), "material": material,
            "builder": builder, "complex": rng.choice(COMPLEXES[builder]) if builder else "",
            "year": rng.randint(2008, 2025) if modern else rng.randint(1962, 2005),
            "series": ("элитка" if modern else
                       rng.choice(["104 серия", "105 серия", "106 серия"]) if material == "panel" else
                       rng.choice(["хрущевка", "индивидуальная планировка", "сталинка"])),
            "floors": (rng.randint(9, 18) if material == "monolith" else rng.choice([5, 9]) if material == "panel"
                       else rng.choice([4, 5, 9])),
        }
        if not fresh:
            pool.append(building)
        return building

    def _address(self, building):
        """Адрес приходит в разном написании, как на настоящих сайтах."""
        street, number = building["street"], building["number"]
        form = self.rng.random()
        if form < 0.5:
            return street, number
        if form < 0.7:
            return f"ул. {street} {number}", ""
        if form < 0.8:
            return f"Бишкек, {street} {number}", ""
        if form < 0.9:
            return street.lower(), number
        if form < 0.95:
            cross = self.rng.choice([x for x in ("Тыналиева", "Панфилова", "Горького") if x != street])
            return f"{street}/{cross}", number
        return f"{street} {number} (рядом с Вефой)", ""

    def _new_id(self):
        external_id = f"demo-{self.next_id}"
        self.next_id += 1
        return external_id

    def _phone(self):
        i = self.rng.randrange(AGENT_PHONES) if self.rng.random() < 0.4 else f"owner-{self.next_id}"
        return hashlib.sha256(f"demo-phone-{i}".encode()).hexdigest()

    def plain(self, appear, rate, fresh_building=False):
        rng = self.rng
        district = rng.choices(list(MARKET), weights=[w for w, _ in MARKET.values()])[0]
        multiplier = MARKET[district][1]
        building = self._building(district, fresh=fresh_building)
        deal = "sale" if rng.random() < 0.74 else "rent"
        ptype = rng.choices(["apartment", "house", "commercial"], weights=[0.82, 0.13, 0.05])[0]

        floors_total, floor = building["floors"], None
        if ptype == "apartment":
            rooms = rng.choices([1, 2, 3, 4, 5], weights=[0.26, 0.36, 0.26, 0.09, 0.03])[0]
            area = max(18.0, min(260.0, 24 + rooms * 19 + rng.gauss(0, 7)))
            floor = rng.randint(1, floors_total)
        elif ptype == "house":
            rooms, area, floors_total = rng.randint(3, 7), rng.uniform(70, 340), rng.randint(1, 3)
        else:
            rooms, area, floor = None, rng.uniform(30, 400), rng.randint(1, 3)
        area = round(area, 1)

        condition = rng.choices(list(CONDITIONS), weights=[w for w, _ in CONDITIONS.values()])[0]
        months_passed = max(0, (appear - self.first_day).days / 30.4)
        distance_km = geo.distance_m(building["lat"], building["lng"], *settings.CITY_CENTER) / 1000
        ppm2 = (PRICE_BASE * multiplier * math.exp(-0.03 * distance_km) * CONDITIONS[condition][1]
                * MATERIAL_FACTOR[building["material"]] * TYPE_FACTOR[ptype] * BUILDERS.get(building["builder"], 1.0)
                * (65 / area) ** 0.07 * math.exp(rng.gauss(0, 0.08)))
        if ptype == "apartment" and floor in (1, floors_total):
            ppm2 *= 0.94 if floor == 1 else 0.97
        if building["series"] == "элитка":
            ppm2 *= 1.06
        ppm2 *= market_factor(deal, months_passed, appear.month)
        if deal == "rent":
            ppm2 *= 0.0068
        price = ppm2 * area

        currency = "KGS" if rng.random() < 0.1 else "USD"
        address, number = self._address(building)
        kind = {"apartment": "квартира", "house": "дом", "commercial": "помещение"}[ptype]
        aliases = normalize.DISTRICTS[district]["aliases"]
        return {
            "source": "demo", "external_id": self._new_id(), "url": "",
            "title": f"{rooms}-комн. {kind}, {area} м²" if rooms else f"{kind.capitalize()}, {area} м²",
            "description": DESCRIPTION, "deal_type": deal, "property_type": ptype,
            "price": round(price * rate if currency == "KGS" else price, 0 if deal == "sale" else 2),
            "currency": currency, "area": area, "rooms": rooms, "floor": floor, "floors_total": floors_total,
            "condition": condition, "material": building["material"],
            "series": building["series"] if ptype == "apartment" else "",
            "complex_name": building["complex"] if ptype == "apartment" else "",
            "builder": building["builder"] if ptype == "apartment" else "",
            "year_built": building["year"], "district_raw": rng.choice(aliases) if rng.random() < 0.3 else district,
            "address_raw": address, "house_number_raw": number, "lat": building["lat"], "lng": building["lng"],
            "phone_hash": self._phone(), "published_at": f"{appear.isoformat()}T10:00:00",
        }

    def _prepare_geocache(self, listing, lat, lng, precision="exact"):
        street, house = normalize.parse_address(listing["address_raw"], listing["house_number_raw"])
        district = normalize.normalize_district(listing["district_raw"], listing["address_raw"], listing["description"])
        query = "demo|" + geo.geocode_query(street, house, district)
        self.geo_rows[query] = GeoCache(query=query, found=True, lat=lat, lng=lng, precision=precision)

    def _copy(self, base, appear, **changes):
        return dict(base, external_id=self._new_id(), published_at=f"{appear.isoformat()}T10:00:00", **changes)

    def batch(self, appear, rate):
        """Одно новое объявление и, если это дубликат, его копии."""
        rng = self.rng
        trap = rng.choices(self.trap_names + ["plain"], weights=self.trap_weights + [self.plain_weight])[0]
        special = trap in ("mismatch", "verified", "geocoded", "no_coords", "cluster", "placeholder")
        listing = self.plain(appear, rate, fresh_building=special)
        result = [listing]
        if trap == "no_house":
            listing["address_raw"], listing["house_number_raw"] = rng.choice(NO_HOUSE_NAMES), ""
        elif trap == "only_district":
            name = normalize.normalize_district(listing["district_raw"]) or "Джал"
            listing["address_raw"] = rng.choice([name, f"мкр {name}", f"район {name}"])
            listing["house_number_raw"] = ""
        elif trap == "landmark":
            listing["address_raw"], listing["house_number_raw"] = rng.choice(LANDMARK_ADDRESSES), ""
        elif trap == "empty_address":
            listing["address_raw"], listing["house_number_raw"] = "", rng.choice(["", "34", "3"])
        elif trap == "unparsed":
            listing["address_raw"], listing["house_number_raw"] = rng.choice(UNPARSED), rng.choice(["", "контур 7"])
        elif trap == "placeholder":
            listing["lat"], listing["lng"] = settings.GEO_PLACEHOLDERS[0]
        elif trap == "no_coords":
            if rng.random() < 0.5:  # геокодер нашёл только улицу: это не дом, запись всё равно пропускается
                self._prepare_geocache(listing, listing["lat"], listing["lng"], precision="street")
            listing["lat"], listing["lng"] = None, None
        elif trap == "city_center":
            listing["lat"], listing["lng"] = settings.CITY_CENTER
        elif trap == "outside":
            listing["lat"], listing["lng"] = rng.choice(OUTSIDE_POINTS)
        elif trap == "price_range":
            listing["price"] = round(listing["area"] * (rng.choice([20, 30000]) if listing["deal_type"] == "sale"
                                                        else rng.choice([0.2, 400])), 2)
            listing["currency"] = "USD"
        elif trap == "no_price":
            listing[rng.choice(["price", "area"])] = None
        elif trap == "area_range":
            listing["area"] = rng.choice([2.5, 25000.0])
        elif trap == "currency":
            listing["currency"] = rng.choice(["EUR", "RUB", "тенге", ""])
        elif trap == "broken":
            result[0] = {"source": "demo", "external_id": listing["external_id"], "битое_поле": "значение"}
        elif trap == "mismatch":
            shift = rng.uniform(0.004, 0.011)
            self._prepare_geocache(listing, round(listing["lat"] + shift, 5), round(listing["lng"] - shift, 5))
        elif trap == "verified":
            self._prepare_geocache(listing, round(listing["lat"] + rng.uniform(-0.0006, 0.0006), 5),
                                   round(listing["lng"] + rng.uniform(-0.0006, 0.0006), 5))
        elif trap == "geocoded":
            point = listing["lat"], listing["lng"]
            self._prepare_geocache(listing, *point)
            listing["lat"], listing["lng"] = rng.choice(settings.GEO_PLACEHOLDERS[:1] + [(None, None)])
        elif trap == "outlier":
            factor = rng.uniform(5.5, 7) if rng.random() < 0.5 else rng.uniform(0.12, 0.16)
            listing["price"] = round(listing["price"] * factor, 2)
        elif trap == "cluster":
            listing["lat"], listing["lng"] = rng.choice(self.clusters)
        elif trap == "unknown_district":
            listing["district_raw"] = rng.choice(UNKNOWN_DISTRICTS)
        elif trap == "swapped":
            listing["lat"], listing["lng"] = listing["lng"], listing["lat"]
        elif trap == "twin":
            result.append(self._copy(
                listing, appear, price=round(listing["price"] * rng.uniform(0.97, 1.03), 2),
                lat=round(listing["lat"] + rng.uniform(-0.0003, 0.0003), 5),
                lng=round(listing["lng"] + rng.uniform(-0.0003, 0.0003), 5),
                phone_hash=self._phone() if rng.random() < 0.5 else listing["phone_hash"]))
        elif trap == "republished":
            result.append(self._copy(
                listing, appear, price=round(listing["price"] * rng.uniform(0.98, 1.02), 2),
                lat=round(listing["lat"] + rng.uniform(0.002, 0.004), 5),
                lng=round(listing["lng"] + rng.uniform(0.002, 0.004), 5)))
        elif trap == "disputed_twin":
            changes = rng.choice([{"area": round(listing["area"] * 1.012, 1)},
                                  {"floors_total": (listing["floors_total"] or 1) + 1},
                                  {"floor": None}])
            result.append(self._copy(listing, appear, price=round(listing["price"] * rng.uniform(0.96, 1.04), 2),
                                     lat=round(listing["lat"] + rng.uniform(-0.0002, 0.0002), 5),
                                     lng=round(listing["lng"] + rng.uniform(-0.0002, 0.0002), 5),
                                     phone_hash=hashlib.sha256(f"demo-other-{self.next_id}".encode()).hexdigest(),
                                     **changes))
        return result


class Listed:
    """Объявление на рынке: снимается в свой день, цена может снижаться."""

    __slots__ = ("payload", "vanish", "drops")

    def __init__(self, payload, vanish, drops):
        self.payload, self.vanish, self.drops = payload, vanish, drops

    def on(self, day):
        payload = self.payload
        if self.drops and isinstance(payload.get("price"), (int, float)):
            factor = 1.0
            for when, change in self.drops:
                if when <= day:
                    factor *= change
            if factor != 1.0:
                payload = dict(payload, price=round(payload["price"] * factor, 2))
        return {"external_id": payload["external_id"], "payload": payload}


class Command(BaseCommand):
    help = "Создать демо-данные: вымышленные объявления с историей снимков. Реальные данные не смешиваются"

    def add_arguments(self, parser):
        parser.add_argument("--n", type=int, default=3000, help="примерно столько активных объявлений в конце периода")
        parser.add_argument("--months", type=int, default=30)
        parser.add_argument("--clear", action="store_true", help="сначала удалить прежние демо-данные")
        parser.add_argument("--seed", type=int, default=42)
        parser.add_argument("--date", type=date.fromisoformat, help="последняя дата истории, по умолчанию сегодня")

    def handle(self, *args, **options):
        today = options["date"] or timezone.localdate()
        if Property.objects.exclude(source="demo").exists() or RejectedListing.objects.exclude(source="demo").exists():
            raise CommandError("В базе есть реальные объявления: демо-данные с ними не смешиваются")
        if options["clear"]:
            self._clear()
            self.stdout.write("Прежние демо-данные удалены")
        elif Property.objects.filter(source="demo").exists():
            raise CommandError("Демо-данные уже есть. Чтобы создать заново, добавьте --clear")
        if options["n"] <= 0:
            return
        with track("seed_demo", "seed_demo", today, "demo") as run:
            run.rows = self._generate(options["n"], options["months"], options["seed"], today)
            active = Property.objects.filter(source="demo", is_active=True).count()
            run.message = f"Снимков {run.rows}, активных объявлений в конце периода {active}"
        self.stdout.write(self.style.SUCCESS(run.message))

    def _generate(self, n, months, seed, today):
        rng = random.Random(seed)
        dates = history_dates(today, months)
        normalize.load_dictionaries()
        seed_external_series(dates[0], today, rng)
        generator = Generator(rng, dates[0])
        marts = "build_marts" in get_commands()
        market_size = round(n / ACCEPTED_SHARE)
        span = max((dates[-1] - dates[0]).days, 1)
        active = []
        previous = dates[0] - timedelta(days=30)
        for day in dates:
            rate = usd_rate(day)
            active = [item for item in active if item.vanish > day]
            target = round(market_size * (START_SHARE + (1 - START_SHARE) * (day - dates[0]).days / span))
            gap = max((day - previous).days, 1)
            while len(active) < target:
                appear = previous + timedelta(days=rng.randint(1, gap))
                for payload in generator.batch(appear, rate):
                    drops = []
                    if rng.random() < 0.38:
                        when = appear + timedelta(days=rng.randint(15, 90))
                        drops.append((when, rng.uniform(0.93, 0.98)))
                        if rng.random() < 0.25:
                            drops.append((when + timedelta(days=rng.randint(15, 60)), rng.uniform(0.94, 0.98)))
                    life = gap + 35 + int(rng.expovariate(1 / 110))
                    active.append(Listed(payload, appear + timedelta(days=life), drops))
            if generator.geo_rows:
                GeoCache.objects.bulk_create(generator.geo_rows.values(), ignore_conflicts=True, batch_size=200)
                generator.geo_rows = {}
            with track("ingest_listings", "ingest", day, "demo") as run:
                run.rows = lake.write_bronze("demo", day, [item.on(day) for item in active])
            call_command("clean", f"--date={day}", "--source=demo", stdout=io.StringIO())
            if marts:
                call_command("build_marts", f"--date={day}", stdout=io.StringIO())
            self.stdout.write(f"{day}: в потоке {run.rows}")
            previous = day
        return len(dates)

    @transaction.atomic
    def _clear(self):
        Property.objects.filter(source="demo").delete()
        RejectedListing.objects.filter(source="demo").delete()
        ReviewItem.objects.filter(Q(key__contains="demo:") | Q(payload__source="demo")).delete()
        GeoCache.objects.filter(query__startswith="demo|").delete()
        FactMacro.objects.filter(source="demo").delete()
        FactMaterialPrice.objects.filter(source="demo").delete()
        PipelineRun.objects.filter(source="demo").delete()
        # Команда работает, только если реальных объявлений нет, поэтому витрины содержат лишь демо.
        FactListingSnapshot.objects.all().delete()
        for model in (FactHexPriceDaily, FactDistrictPriceDaily, FactMonthlyPrice, FactForecast, QualityDaily):
            model.objects.all().delete()
        shutil.rmtree(os.path.join(settings.LAKE_ROOT, "bronze", "source=demo"), ignore_errors=True)
        shutil.rmtree(os.path.join(settings.LAKE_ROOT, "silver"), ignore_errors=True)
