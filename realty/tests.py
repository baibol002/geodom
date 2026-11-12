"""Тесты слоя приёма. Все образцы вымышленные, сеть запрещена: любой запрос наружу роняет тест."""
import json
import shutil
import sys
import tempfile
import time as clock
import types
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import h3
import requests
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.http import QueryDict
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from config import charts
from config.charts import num
from config.testing import ProClient
from realty import cleaning, dedupe, geo, maps, normalize, selectors, staff, streets, validator, views
from realty.models import (District, Favorite, GeoCache, Landmark, Property, RejectedListing, ReviewItem,
                           SavedSearch)
from realty.scrapers import base, house, lalafo
from warehouse import lake
from warehouse import quality as warehouse_quality
from warehouse.marts import dim_date
from warehouse.models import (DimLocation, DimProperty, DimSource, FactListingSnapshot, FactMacro, FactMaterialPrice,
                              FactMonthlyPrice, PipelineRun)

DAY = date(2026, 3, 10)
POINT = (42.8745, 74.6102)  # обычная точка в городе: не заглушка и не центр района


def raw_listing(**changes):
    values = dict(source="house", external_id="1", deal_type="sale", property_type="apartment", price=70000,
                  currency="USD", area=60, rooms=2, floor=3, floors_total=9, address_raw="Киевская",
                  house_number_raw="95", lat=POINT[0], lng=POINT[1])
    values.update(changes)
    return base.RawListing(**values)


def house_payload(pk, address="Киевская", number="95", lat=POINT[0], lng=POINT[1], usd=70000, kgs=None, square=60,
                  rooms=2, floor=3, floors=9, type_id=1, category=1, currency_id=2, **extra):
    record = {
        "id": pk, "region": 1, "town": 2, "category": category, "type_id": type_id, "created_at": "2026-01-15 09:30:00",
        "slug": f"vymyshlennyi-{pk}", "phones": ["+996 700 000 111"], "all_phones": ["+996 700 000 111"],
        "user_id": 77, "user_name": "Вымышленный Продавец", "user_image": "https://example.test/avatar.jpg",
        "user_hash": "abc", "images": ["https://example.test/a.jpg"], "currency_id": currency_id,
        "prices": [{"id": 1, "price": kgs if kgs is not None or usd is None else round(usd * 87.5), "m2_price": 1000},
                   {"id": 2, "price": usd, "m2_price": 1000}],
        "rooms": rooms, "building_type": 3, "material": None, "serie": 11, "year": 2020, "floors": floors, "floor": floor,
        "square": square, "address": address, "house_number": number, "latitude": lat, "longitude": lng, "condition": 3,
        "description": "Вымышленное описание, тел. 0700 000 111", "rental_term": None, "district": 3, "micro_district": 171,
        "banner": {"text": "реклама"}, "mortgage_data": {"bank": "тест"}, "credit": {"rate": 1},
    }
    record.update(extra)
    return record


def lalafo_payload(pk, title="2 комнаты, 65 м², Асанбай мкр Элитка, 5 этаж, Евроремонт",
                   description="Вымышленная квартира. Адрес: ул. Сагымбая Манасчы 290. Звоните +996 555 000 222",
                   lat=42.8201, lng=74.6222, price=90000, currency="USD", category_id=2046, district="Асанбай мкр"):
    return {"id": pk, "category_id": category_id, "city_id": 103184, "city": "Бишкек", "title": title,
            "description": description, "lat": lat, "lng": lng, "price": price, "currency": currency,
            "mobile": "+996555000222", "url": f"/bishkek/ads/vymyshlennoe-{pk}", "created_time": 1767225600,
            "updated_time": 1767225600, "address": None, "user": {"username": "Вымышленный", "avatar": "x.jpg"},
            "user_id": 5, "user_ids": [5], "images": [{"original_url": "https://example.test/x.jpg"}],
            "params": [{"id": 357, "name": "Район Бишкека", "value": district, "value_id": 1}] if district else []}


def next_f_page(records):
    """Страница той же структуры, что у house.kg: JSON разбит на блоки self.__next_f."""
    blob = '12:["$","div",null,{"ads":' + json.dumps(records, ensure_ascii=False, separators=(",", ":")) + "}]"
    middle = len(blob) // 2
    chunks = [blob[:middle], blob[middle:]]
    scripts = "".join('<script>self.__next_f.push([1,"' + json.dumps(c, ensure_ascii=False)[1:-1] + '"])</script>'
                      for c in chunks)
    return f"<html><body>{scripts}</body></html>"


class NoNetworkCase(TestCase):
    """Запросы наружу запрещены, озеро лежит во временной папке."""

    def setUp(self):
        self.lake_root = tempfile.mkdtemp(prefix="geodom-test-")
        self.addCleanup(shutil.rmtree, self.lake_root, ignore_errors=True)
        override = override_settings(LAKE_ROOT=self.lake_root)
        override.enable()
        self.addCleanup(override.disable)
        guard = mock.patch("requests.sessions.Session.request", side_effect=AssertionError("сеть в тестах запрещена"))
        self.network = guard.start()
        self.addCleanup(guard.stop)
        normalize.reload_dictionaries()
        self.addCleanup(normalize.reload_dictionaries)

    def bronze(self, records, day=DAY, source="house", parsed=True):
        lake.write_bronze(source, day, [{"external_id": str(r["id"]), "payload": base.scrub(r) if parsed else r}
                                        for r in records])


class DistrictTests(TestCase):
    def setUp(self):
        normalize.reload_dictionaries()

    def test_aliases_and_typos_are_found(self):
        cases = {"Джал": "Джал", "Джаль": "Джал", "Jal": "Джал", "джалл": "Джал", "Нижний Джал (Джал-23)": "Джал",
                 "Джал-15": "Джал", "Асанбай мкр": "Асанбай", "асанбаи": "Асанбай", "Восток-5 мкр": "Восток-5",
                 "Восток 5": "Восток-5", "Юг-2": "Юг-2", "Юг2": "Юг-2", "Аламедин-1 мкр": "Аламедин-1",
                 "Тунгуч мкр": "Тунгуч", "Ак-Орго": "Ак-Орго", "Кок-Жар мкр": "Кок-Жар", "Арча-Бешик ж/м": "Арча-Бешик",
                 "Рабочий городок": "Рабочий городок", "Центр": "Центр", "Золотой квадрат": "Золотой квадрат",
                 "Токолдош": "Токольдош", "Дордой": "Дордой", "Кызыл-Аскер": "Кызыл-Аскер", "Пишпек": "Пишпек",
                 "Учкун": "Учкун", "8 мкр": "8 мкр"}
        for text, expected in cases.items():
            self.assertEqual(normalize.normalize_district(text), expected, text)

    def test_unrelated_words_are_not_districts(self):
        for text in ("Лондон", "Вокзал", "Кант", "банан", "Каракол", "торговый центр", "Джалал-Абад", "Советская/Скрябина",
                     "Маевка с.", "micro_district:171", "Юго-восток", "Север"):
            self.assertEqual(normalize.normalize_district(text), "", text)

    def test_address_and_description_are_used(self):
        self.assertEqual(normalize.normalize_district("", "Джаль 23", ""), "Джал")
        self.assertEqual(normalize.normalize_district("", "Киевская 95, Центр", ""), "Центр")
        self.assertEqual(normalize.normalize_district("", "", "Квартира в мкр Асанбай, рядом школа"), "Асанбай")
        # «центр» в обычном тексте про торговый центр районом не считается
        self.assertEqual(normalize.normalize_district("", "", "Рядом торговый центр и восток города"), "")
        self.assertEqual(normalize.normalize_district("Лондон", "", "в мкр Тунгуч"), "Тунгуч")

    def test_load_dictionaries_is_idempotent_and_keeps_admin_aliases(self):
        first = normalize.load_dictionaries()
        self.assertGreater(first["districts"], 20)
        self.assertGreater(first["landmarks"], 10)
        row = District.objects.get(name="Джал")
        row.aliases.append("micro_district:171")
        row.save()
        Landmark.objects.create(name="Своё место", aliases=["своё место"])
        second = normalize.load_dictionaries()
        self.assertEqual(second["districts"], first["districts"])
        self.assertEqual(second["landmarks"], first["landmarks"] + 1)
        self.assertIn("micro_district:171", District.objects.get(name="Джал").aliases)
        self.assertEqual(normalize.normalize_district("micro_district:171"), "Джал")
        self.assertEqual(normalize.find_landmark("возле Своё место")["name"], "Своё место")

    def test_landmarks_are_found_but_have_no_invented_precision(self):
        for text, name in (("рядом с Вефой", "Вефа"), ("Вефа ТЦ", "Вефа"), ("Азия Молл", "Азия Молл"),
                           ("напротив Дворца спорта", "Дворец спорта"), ("Ошский рынок", "Ошский рынок")):
            self.assertEqual(normalize.find_landmark(text)["name"], name, text)
        self.assertIsNone(normalize.find_landmark("Киевская 95"))


class AddressTests(TestCase):
    SPEC = [  # все реальные примеры из SPEC.md и что должно получиться: (адрес, номер) -> (улица, дом)
        (("Фрунзе", "571"), ("Фрунзе", "571")),
        (("Бишкек, Токомбаева 21/6", None), ("Токомбаева", "21/6")),
        (("Ахунбаева", None), ("Ахунбаева", "")),
        (("с. Орто-Сай, контур 13", "контур 13"), ("", "")),
        (("", "34"), ("", "34")),
        (("3", ""), ("", "")),
        (("Медерова 44/2 / Жукеева-Пудовкина", "44"), ("Медерова", "44/2")),
        (("Ахунбаева/Тыналиева", "45"), ("Ахунбаева", "45")),
        (("Байтик Баатыра (недалеко от Южных ворот)", None), ("Байтик Баатыра", "")),
        (("куттубаева", "19"), ("Куттубаева", "19")),
        (("ЛьваТолстого", None), ("Льва Толстого", "")),
        (("советская", None), ("Советская", "")),
    ]
    OTHERS = [
        (("ул. Горького", "7"), ("Горького", "7")),
        (("Проспект Чынгыза Айтматова", "94"), ("Айтматова", "94")),
        (("улица Жоомарта Боконбаева, 103", None), ("Боконбаева", "103")),
        (("Шевченко", "125, 127"), ("Шевченко", "125")),
        (("Матросова, 1а ст2", "1/1Б"), ("Матросова", "1/1б")),
        (("ул. 7-Апреля, 155в/ул. Горького", "Блок Е"), ("7 Апреля", "155в")),
        (("Целинная улица", ""), ("Целинная", "")),
        (("токтогул", "93"), ("Токтогула", "93")),
        (("Бишкек, улица Вымышленная 67", None), ("Вымышленная", "67")),
        (("Киевская 95 (рядом с Вефой)", None), ("Киевская", "95")),
        (("мкр Джал 12", None), ("мкр Джал", "12")),
        (("мкр Джал 23", None), ("мкр Джал 23", "")),  # Джал-23 — название района, а не дом
        (("мкр Восток 5", None), ("мкр Восток 5", "")),
        (("10 мкр 25", None), ("10 мкр", "25")),
        (("Киевская 95 кв 12", None), ("Киевская", "95")),
        (("Киевская д. 5", None), ("Киевская", "5")),
        (("Свердловский район, ул. Токтогула 12", None), ("Токтогула", "12")),
        (("мкр Асанбай, ул. Токомбаева 5", None), ("Токомбаева", "5")),
        (("ул.Киевская", "7"), ("Киевская", "7")),
        (("рядом с Вефой", None), ("", "")),
        (("с. Тамчы, Иссык-Кульская область", None), ("", "")),
        ((None, None), ("", "")),
        (("Киевская", "0"), ("Киевская", "")),
    ]

    def test_spec_examples(self):
        for (address, number), expected in self.SPEC:
            self.assertEqual(normalize.parse_address(address, number), expected, repr((address, number)))

    def test_other_shapes(self):
        for (address, number), expected in self.OTHERS:
            self.assertEqual(normalize.parse_address(address, number), expected, repr((address, number)))

    def test_address_from_description(self):
        for text, street, number in (("Адрес: ул. Сагымбая Манасчы 290, рядом парк", "Сагымбая Манасчы", "290"),
                                     ("Район Вефы, ул. Горького 7.", "Горького", "7"),
                                     ("Продаю, Токтогула 12, 3 этаж", "Токтогула", "12")):
            found = normalize.address_from_text(text)
            self.assertEqual(normalize.parse_address(found), (street, number), text)
        for text in ("Продаётся 2", "Продление 1 час-300", "2 комнаты, 5 этаж", "Рядом Киевская 5 минут пешком",
                     "ул. Горького", "хороший район 12 школа", "ул. Алматинка. Этаж 8", "Живу в мкр Восток 5",
                     "ул. Вымышленная этаж 3"):
            self.assertEqual(normalize.address_from_text(text), "", text)


class TextParsingTests(TestCase):
    def test_numbers(self):
        cases = {"85 000 $": 85000, "1 200,5": 1200.5, "1.200.000": 1200000, "60,5": 60.5, "85,000": 85000,
                 "0,5": 0.5, 42: 42, 42.5: 42.5, "нет": None, None: None, "": None, True: None, "1,200.50": 1200.5}
        for value, expected in cases.items():
            self.assertEqual(normalize.parse_number(value), expected, repr(value))

    def test_currency(self):
        for value, expected in (("USD", "USD"), ("$", "USD"), ("KGS", "KGS"), ("сом", "KGS"), ("EUR", ""), ("", ""), (None, "")):
            self.assertEqual(normalize.parse_currency(value), expected, repr(value))

    def test_condition_and_material(self):
        for text, expected in (("Евроремонт", "euro"), ("Дизайнерский ремонт", "euro"), ("ПСО (под самоотделку)", "pso"),
                               ("Свежий ремонт", "good"), ("Косметический ремонт", "average"), ("Не достроено", "unfinished"),
                               ("что-то", "unknown"), ("", "unknown")):
            self.assertEqual(normalize.parse_condition(text), expected, text)
        for text, expected in (("кирпичный", "brick"), ("Панельный", "panel"), ("монолит", "monolith"),
                               ("пеноблочный", "block"), ("сэндвич-панели", "other"), ("", "unknown")):
            self.assertEqual(normalize.parse_material(text), expected, text)


class GeoTests(NoNetworkCase):
    def test_hex_cells(self):
        cells = geo.hex_cells(*POINT)
        self.assertEqual({k: h3.get_resolution(v) for k, v in cells.items()}, {"hex_r7": 7, "hex_r8": 8, "hex_r9": 9})
        self.assertEqual(h3.cell_to_parent(cells["hex_r9"], 8), cells["hex_r8"])
        self.assertEqual(h3.cell_to_parent(cells["hex_r9"], 7), cells["hex_r7"])
        ring = geo.cell_ring(cells["hex_r8"])
        self.assertEqual(ring[0], ring[-1])
        self.assertTrue(all(70 < lng < 80 and 40 < lat < 45 for lng, lat in ring))
        self.assertTrue(geo.in_city(*geo.cell_center(cells["hex_r8"])))

    def test_grid_distance(self):
        cell = geo.hex_cells(*POINT)["hex_r9"]
        near = next(c for c in geo.neighbors(cell) if c != cell)
        self.assertEqual(geo.grid_distance(cell, cell), 0)
        self.assertEqual(geo.grid_distance(cell, near), 1)
        self.assertEqual(geo.grid_distance(cell, ""), 999)

    def test_bounds_and_swap(self):
        self.assertTrue(geo.in_city(*POINT))
        self.assertFalse(geo.in_city(42.49, 78.39))
        self.assertEqual(geo.fix_swapped(POINT[1], POINT[0]), POINT)
        self.assertEqual(geo.fix_swapped(*POINT), POINT)
        self.assertEqual(geo.fix_swapped(42.49, 78.39), (42.49, 78.39))

    def test_distance(self):
        self.assertAlmostEqual(geo.distance_m(42.87, 74.60, 42.88, 74.60), 1112, delta=3)

    def test_placeholders(self):
        lat, lng = settings.GEO_PLACEHOLDERS[0]
        self.assertTrue(geo.is_placeholder(lat, lng))
        self.assertTrue(geo.is_placeholder(lat + 0.0002, lng))  # 22 м
        self.assertFalse(geo.is_placeholder(lat + 0.0006, lng))  # 66 м
        self.assertTrue(geo.is_placeholder(*settings.CITY_CENTER))
        center = normalize.DISTRICTS["Тунгуч"]
        self.assertTrue(geo.is_placeholder(center["lat"], center["lng"]))
        self.assertFalse(geo.is_placeholder(*POINT))

    def nominatim(self, answer):
        response = mock.Mock()
        response.json.return_value = answer
        response.raise_for_status.return_value = None
        patcher = mock.patch("realty.geo.requests.get", return_value=response)
        self.addCleanup(patcher.stop)
        pause = mock.patch("realty.geo.time.sleep")
        pause.start()
        self.addCleanup(pause.stop)
        return patcher.start()

    def test_nominatim_request_and_cache(self):
        get = self.nominatim([{"lat": "42.87", "lon": "74.61", "addresstype": "building",
                               "address": {"house_number": "95", "road": "Киевская"}}])
        first = geo.geocode("Киевская", "95", "Центр")
        self.assertTrue(first["found"])
        self.assertEqual(first["precision"], "exact")
        kwargs = get.call_args.kwargs
        self.assertEqual(kwargs["params"]["q"], "Киевская, 95, Центр, Бишкек")
        self.assertEqual(kwargs["params"]["bounded"], 1)
        self.assertEqual(kwargs["headers"], {"User-Agent": settings.PROJECT_UA})
        settings.PROJECT_UA.encode("ascii")  # кириллица в заголовке роняла запросы в старой версии
        self.assertEqual(geo.geocode("Киевская", "95", "Центр"), first)
        self.assertEqual(get.call_count, 1)

    def test_network_false_uses_only_cache(self):
        get = self.nominatim([])
        self.assertIsNone(geo.geocode("Киевская", "95", network=False))
        get.assert_not_called()
        GeoCache.objects.create(query="Киевская, 95, Бишкек", found=True, lat=42.87, lng=74.61, precision="exact")
        self.assertEqual(geo.geocode("Киевская", "95", network=False)["lat"], 42.87)

    def test_building_without_number_is_not_a_house(self):
        self.nominatim([{"lat": "42.87", "lon": "74.61", "addresstype": "building", "address": {"road": "Киевская"}}])
        self.assertEqual(geo.geocode("Киевская", "95")["precision"], "street")

    def test_street_level_is_not_a_house(self):
        self.nominatim([{"lat": "42.87", "lon": "74.61", "addresstype": "road", "category": "highway",
                         "address": {"road": "Киевская"}}])
        self.assertEqual(geo.geocode("Киевская", "95")["precision"], "street")
        self.nominatim([{"lat": "42.87", "lon": "74.61", "addresstype": "building",
                         "address": {"house_number": "12", "road": "Киевская"}}])
        self.assertEqual(geo.geocode("Киевская", "95а")["precision"], "street")  # другой номер дома

    def test_district_unknown_to_osm_falls_back(self):
        found = {"lat": "42.87", "lon": "74.61", "addresstype": "building", "address": {"house_number": "95"}}
        response = mock.Mock(raise_for_status=mock.Mock(return_value=None))
        response.json.side_effect = [[], [found]]
        pause = mock.patch("realty.geo.time.sleep")
        pause.start()
        self.addCleanup(pause.stop)
        with mock.patch("realty.geo.requests.get", return_value=response) as get:
            answer = geo.geocode("Киевская", "95", "Золотой квадрат")
        self.assertEqual(answer["precision"], "exact")
        self.assertEqual([c.kwargs["params"]["q"] for c in get.call_args_list],
                         ["Киевская, 95, Золотой квадрат, Бишкек", "Киевская, 95, Бишкек"])
        self.assertEqual(GeoCache.objects.count(), 2)
        self.assertEqual(geo.geocode("Киевская", "95", "Золотой квадрат", network=False)["precision"], "exact")

    def test_failure_is_not_cached(self):
        pause = mock.patch("realty.geo.time.sleep")
        pause.start()
        self.addCleanup(pause.stop)
        with mock.patch("realty.geo.requests.get", side_effect=requests.ConnectionError("нет сети")):
            self.assertIsNone(geo.geocode("Киевская", "95"))
        self.assertFalse(GeoCache.objects.exists())

    def test_answer_outside_city_is_not_found(self):
        self.nominatim([{"lat": "42.49", "lon": "78.39", "addresstype": "building", "address": {"house_number": "95"}}])
        self.assertFalse(geo.geocode("Киевская", "95")["found"])


class ValidatorTests(NoNetworkCase):
    def assertRejected(self, reason, **changes):
        decision = validator.validate(raw_listing(**changes), day=DAY)
        self.assertEqual((decision.status, decision.reason), ("rejected", reason), decision.detail)
        self.assertEqual(decision.fields, {})
        return decision

    def test_accepted_is_exact_and_normalized(self):
        decision = validator.validate(raw_listing(address_raw="киевская", district_raw="Джаль"), day=DAY)
        self.assertEqual(decision.status, "accepted")
        f = decision.fields
        self.assertEqual(f["geo_precision"], "exact")
        self.assertEqual(f["geo_source"], "card")
        self.assertEqual((f["street"], f["house_number"], f["address"]), ("Киевская", "95", "Киевская 95"))
        self.assertEqual(f["district"], "Джал")
        self.assertEqual((f["lat"], f["lng"]), POINT)
        self.assertEqual(f["hex_r8"], geo.hex_cells(*POINT)["hex_r8"])
        self.assertAlmostEqual(f["price_per_m2"], 70000 / 60, places=1)
        property_fields = {x.name for x in Property._meta.get_fields()}
        self.assertLessEqual(set(f), property_fields)

    def test_address_rule(self):
        self.assertRejected("no_address", address_raw="", house_number_raw="")  # координаты без адреса
        self.assertRejected("no_address", address_raw="", house_number_raw="34")
        self.assertRejected("no_address", address_raw="3", house_number_raw="")
        self.assertRejected("no_address", address_raw=None, house_number_raw=None)
        self.assertRejected("no_address", address_raw="Джал", house_number_raw="")  # адрес из района
        self.assertRejected("no_address", address_raw="Арча-Бешик", house_number_raw="63")
        self.assertRejected("no_address", address_raw="Джал-23", house_number_raw="")
        self.assertRejected("no_address", address_raw="рядом с Вефой", house_number_raw="")  # адрес из ориентира
        self.assertRejected("no_address", address_raw="Вефа", house_number_raw="5")
        self.assertRejected("no_address", address_raw="г. Бишкек", house_number_raw="")  # адрес из города
        self.assertRejected("no_house_number", address_raw="Ахунбаева", house_number_raw=None)
        self.assertRejected("no_house_number", address_raw="Байтик Баатыра (недалеко от Южных ворот)", house_number_raw=None)
        self.assertRejected("no_house_number", address_raw="Киевская", house_number_raw="контур 13")
        self.assertRejected("unparsed_address", address_raw="с. Орто-Сай, контур 13", house_number_raw="контур 13")

    def test_microdistrict_with_house_is_an_address(self):
        decision = validator.validate(raw_listing(address_raw="мкр Джал 12", house_number_raw=""), day=DAY)
        self.assertEqual(decision.status, "accepted")
        self.assertEqual(decision.fields["address"], "мкр Джал 12")
        self.assertRejected("no_house_number", address_raw="мкр Джал 23", house_number_raw="")

    def test_street_equal_to_district_name_is_still_a_street(self):
        decision = validator.validate(raw_listing(address_raw="Молодая Гвардия", house_number_raw="23"), day=DAY)
        self.assertEqual(decision.status, "accepted")

    def test_price_and_area(self):
        self.assertRejected("no_price_area", price=None)
        self.assertRejected("no_price_area", area=None)
        self.assertRejected("no_price_area", price=0)
        self.assertRejected("area_range", area=4.9)
        self.assertRejected("area_range", area=10001)
        self.assertRejected("ppm2_range", price=60 * 79)
        self.assertRejected("ppm2_range", price=60 * 15001)
        self.assertRejected("ppm2_range", deal_type="rent", price=60 * 0.4)
        self.assertRejected("ppm2_range", deal_type="rent", price=60 * 151)
        self.assertRejected("bad_currency", currency="EUR")
        self.assertRejected("bad_currency", currency="")
        self.assertEqual(validator.validate(raw_listing(deal_type="rent", price=600), day=DAY).status, "accepted")

    def test_bad_record(self):
        self.assertRejected("bad_record", deal_type="")
        self.assertRejected("bad_record", property_type="дача")
        self.assertRejected("bad_record", external_id="")
        self.assertRejected("bad_record", daily_rent=True, deal_type="rent", price=600)

    def test_outside_city(self):
        self.assertRejected("outside_city", lat=42.49, lng=78.39)

    def test_swapped_coordinates_are_fixed(self):
        decision = validator.validate(raw_listing(lat=POINT[1], lng=POINT[0]), day=DAY)
        self.assertEqual(decision.status, "accepted")
        self.assertEqual((decision.fields["lat"], decision.fields["lng"]), POINT)

    def test_placeholder_is_not_coordinates(self):
        lat, lng = settings.GEO_PLACEHOLDERS[0]
        self.assertRejected("placeholder_coords", lat=lat, lng=lng)
        self.assertRejected("placeholder_coords", lat=settings.CITY_CENTER[0], lng=settings.CITY_CENTER[1])
        center = normalize.DISTRICTS["Асанбай"]
        self.assertRejected("placeholder_coords", lat=center["lat"], lng=center["lng"])
        self.assertRejected("no_address", lat=lat, lng=lng, address_raw="", house_number_raw="")

    def test_placeholder_with_house_goes_to_geocoder(self):
        GeoCache.objects.create(query="Киевская, 95, Бишкек", found=True, lat=42.8701, lng=74.6011, precision="exact")
        lat, lng = settings.GEO_PLACEHOLDERS[0]
        decision = validator.validate(raw_listing(lat=lat, lng=lng), day=DAY)
        self.assertEqual(decision.status, "accepted")
        self.assertEqual(decision.fields["geo_source"], "nominatim")
        self.assertEqual((decision.fields["lat"], decision.fields["lng"]), (42.8701, 74.6011))

    def test_no_coordinates_uses_geocoder_only_if_allowed(self):
        decision = self.assertRejected("unparsed_address", lat=None, lng=None)
        self.assertIn("геокодер", decision.detail)
        answer = {"found": True, "lat": 42.8701, "lng": 74.6011, "precision": "exact"}
        with mock.patch("realty.validator.geo.geocode", return_value=answer) as geocode:
            decision = validator.validate(raw_listing(lat=None, lng=None), day=DAY, network=True)
        self.assertTrue(geocode.call_args.kwargs["network"])
        self.assertEqual(decision.fields["geo_source"], "nominatim")

    def test_street_level_geocoder_answer_is_refused(self):
        GeoCache.objects.create(query="Киевская, 95, Бишкек", found=True, lat=42.8701, lng=74.6011, precision="street")
        self.assertRejected("unparsed_address", lat=None, lng=None)

    def test_demo_never_goes_online(self):
        decision = validator.validate(raw_listing(source="demo", lat=None, lng=None), day=DAY, network=True)
        self.assertEqual(decision.reason, "unparsed_address")
        self.network.assert_not_called()

    def test_point_far_from_house_goes_to_review(self):
        GeoCache.objects.create(query="Киевская, 95, Бишкек", found=True, lat=POINT[0] + 0.01, lng=POINT[1], precision="exact")
        decision = validator.validate(raw_listing(), day=DAY)
        self.assertEqual((decision.status, decision.reason), ("review", "geo_mismatch"))
        self.assertGreater(decision.fields["geo_distance_m"], settings.GEO_MAX_DISCREPANCY_M)

    def test_point_near_house_is_verified(self):
        GeoCache.objects.create(query="Киевская, 95, Бишкек", found=True, lat=POINT[0] + 0.0005, lng=POINT[1], precision="exact")
        decision = validator.validate(raw_listing(), day=DAY)
        self.assertEqual(decision.status, "accepted")
        self.assertLess(decision.fields["geo_distance_m"], settings.GEO_MAX_DISCREPANCY_M)

    def test_threshold_comes_from_settings(self):
        GeoCache.objects.create(query="Киевская, 95, Бишкек", found=True, lat=POINT[0] + 0.0005, lng=POINT[1], precision="exact")
        with override_settings(GEO_MAX_DISCREPANCY_M=20):
            self.assertEqual(validator.validate(raw_listing(), day=DAY).status, "review")

    def test_som_uses_nearest_past_rate(self):
        FactMacro.objects.create(date=dim_date(DAY - timedelta(days=5)), usd_kgs=80.0)
        FactMacro.objects.create(date=dim_date(DAY + timedelta(days=5)), usd_kgs=100.0)
        decision = validator.validate(raw_listing(price=5_600_000, currency="KGS"), day=DAY)
        self.assertEqual(decision.fields["price_usd"], 70000)
        self.assertEqual(decision.fields["currency"], "KGS")
        self.assertEqual(decision.fields["price_original"], 5_600_000)

    def test_som_fallback_only_without_any_rate(self):
        self.assertEqual(validator.usd_rate(DAY), validator.FALLBACK_USD_KGS)
        FactMacro.objects.create(date=dim_date(DAY + timedelta(days=30)), usd_kgs=90.0)
        self.assertEqual(validator.usd_rate(DAY), 90.0)  # только будущий курс лучше запасного значения

    def test_unknown_district_is_reported(self):
        self.assertEqual(validator.validate(raw_listing(district_raw="Новый массив"), day=DAY).unknown_district, "Новый массив")
        self.assertEqual(validator.validate(raw_listing(district_raw="Джаль"), day=DAY).unknown_district, "")
        decision = validator.validate(raw_listing(district_raw="Вефа ТЦ"), day=DAY)  # ориентир: район по нему, не задача
        self.assertEqual((decision.unknown_district, decision.fields["district"]), ("", "Юг-2"))

    def test_every_reason_is_covered_by_a_rule(self):
        placeholder = settings.GEO_PLACEHOLDERS[0]
        samples = {"no_address": {"address_raw": ""}, "no_house_number": {"house_number_raw": ""},
                   "unparsed_address": {"address_raw": "с. Демо", "house_number_raw": ""},
                   "outside_city": {"lat": 42.49, "lng": 78.39},
                   "placeholder_coords": {"lat": placeholder[0], "lng": placeholder[1]},
                   "no_price_area": {"price": None}, "area_range": {"area": 1}, "ppm2_range": {"price": 10},
                   "bad_currency": {"currency": "EUR"}, "bad_record": {"deal_type": ""}}
        GeoCache.objects.create(query="Вымышленная, 1, Бишкек", found=True, lat=POINT[0] + 0.01, lng=POINT[1], precision="exact")
        got = {reason: validator.validate(raw_listing(**changes), day=DAY).reason for reason, changes in samples.items()}
        got["geo_mismatch"] = validator.validate(raw_listing(address_raw="Вымышленная", house_number_raw="1"), day=DAY).reason
        self.assertEqual(got, {code: code for code, _ in RejectedListing.REASONS})


def pair_row(pk=1, **changes):
    row = dict(pk=pk, source="house", external_id=str(pk), deal_type="sale", property_type="apartment", rooms=2, area=60.0,
               floor=3, floors_total=9, price_usd=70000.0, hex_r9=geo.hex_cells(*POINT)["hex_r9"], district="Центр",
               phone_hash="", duplicate_of_id=None)
    row.update(changes)
    row["fingerprint"] = dedupe.fingerprint(row)
    return row


def known_pairs():
    """50 пар дубликатов и 50 непар: те же признаки, что встречаются на площадках, с разными вариациями."""
    duplicates, others = [], []
    home = geo.hex_cells(*POINT)["hex_r9"]
    ring1, ring2 = sorted(h3.grid_ring(home, 1)), sorted(h3.grid_ring(home, 2))
    far = geo.hex_cells(42.92, 74.50)["hex_r9"]
    for i in range(50):
        price = 40000.0 + i * 1500
        area = 35.0 + i
        common = dict(price_usd=price, area=area, rooms=1 + i % 4, floor=1 + i % 9, floors_total=9 + i % 5)
        a = pair_row(1, **common)
        rule = i % 5
        if rule == 0:  # та же квартира на другой площадке, цена чуть другая
            b = pair_row(2, **{**common, "price_usd": price * (1 + 0.001 * i)}, source="lalafo")
        elif rule == 1:  # соседняя сота, цена на границе допуска
            b = pair_row(2, **{**common, "price_usd": price * 0.935}, hex_r9=ring1[i % len(ring1)])
        elif rule == 2:  # повторная публикация: тот же телефон, точку продавец поставил чуть дальше
            a = pair_row(1, **common, phone_hash=f"phone-{i}")
            b = pair_row(2, **{**common, "price_usd": price * 1.02}, phone_hash=f"phone-{i}", hex_r9=ring2[i % len(ring2)])
        elif rule == 3:  # координат нет, тот же район
            a = pair_row(1, **common, hex_r9="", district="Джал")
            b = pair_row(2, **{**common, "price_usd": price * 1.01}, hex_r9="", district="Джал")
        else:  # площадь округляется до того же целого
            b = pair_row(2, **{**common, "area": area + 0.3, "price_usd": price * 0.99})
        duplicates.append((f"дубликат {i}, правило {rule}", a, b))

        kind = i % 10
        a = pair_row(1, **common, phone_hash=f"own-{i}")
        change = {"phone_hash": f"other-{i}"}
        if kind == 0:  # цена слишком далеко
            change["price_usd"] = price * 1.2
        elif kind == 1:  # другая квартира в той же соте
            change.update(rooms=common["rooms"] + 1, area=area + 20)
        elif kind == 2:  # другой этаж того же дома
            change["floor"] = common["floor"] + 1
        elif kind == 3:  # всё совпало, но другой конец города
            change["hex_r9"] = far
        elif kind == 4:  # продажа и аренда
            change["deal_type"] = "rent"
        elif kind == 5:  # квартира и дом
            change["property_type"] = "house"
        elif kind == 6:  # риелтор: тот же телефон, другая квартира
            change.update(phone_hash=f"own-{i}", area=area * 2)
        elif kind == 7:  # координат нет, районы разные
            a = pair_row(1, **common, hex_r9="", district="Джал")
            change.update(hex_r9="", district="Асанбай")
        elif kind == 8:  # тот же телефон, цена и площадь разные
            change.update(phone_hash=f"own-{i}", price_usd=price * 1.12, area=area + 15)
        else:  # площадь сильно другая в той же соте
            change["area"] = area * 1.15
        b = pair_row(2, **{**common, **change})
        others.append((f"непара {i}, правило {kind}", a, b))
    return duplicates, others


class DuplicateTests(NoNetworkCase):
    def test_known_pairs(self):
        duplicates, others = known_pairs()
        self.assertEqual((len(duplicates), len(others)), (50, 50))
        for name, a, b in duplicates:
            self.assertEqual(dedupe.classify_pair(a, b), "duplicate", name)
            self.assertEqual(dedupe.classify_pair(b, a), "duplicate", name)
        for name, a, b in others:
            self.assertIsNone(dedupe.classify_pair(a, b), name)
            self.assertIsNone(dedupe.classify_pair(b, a), name)

    def test_disputed_pairs(self):
        home = geo.hex_cells(*POINT)["hex_r9"]
        ring2 = sorted(h3.grid_ring(home, 2))
        a = pair_row(1)
        cases = {"другая этажность": pair_row(2, floors_total=12), "этаж не указан": pair_row(2, floor=None),
                 "площадь рядом с границей округления": pair_row(2, area=60.7),
                 "цена 10%": pair_row(2, price_usd=77000), "две соты": pair_row(2, hex_r9=ring2[0])}
        for name, b in cases.items():
            self.assertEqual(dedupe.classify_pair(a, b), "disputed", name)

    def test_pair_key_is_stable(self):
        a, b = pair_row(1), pair_row(2, source="lalafo")
        self.assertEqual(dedupe.pair_key(a, b), dedupe.pair_key(b, a))
        self.assertEqual(dedupe.pair_key(a, b), "duplicate:house:1|lalafo:2")

    def stored(self, external_id, source="house", **changes):
        decision = validator.validate(raw_listing(source=source, external_id=external_id, **changes), day=DAY)
        return Property.objects.create(**decision.fields, last_seen_at=cleaning.noon(DAY))

    def test_duplicate_points_to_earlier_and_is_kept(self):
        first = self.stored("a")
        second = self.stored("b", source="lalafo", price=71000)
        dedupe.run({first.pk, second.pk})
        second.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual(second.duplicate_of, first)
        self.assertIsNone(first.duplicate_of)
        self.assertEqual(Property.objects.count(), 2)
        self.assertEqual(selectors.clean_qs().count(), 1)

    def test_disputed_goes_to_queue_once(self):
        first = self.stored("a")
        second = self.stored("b", floors_total=12)
        result = dedupe.run({first.pk, second.pk})
        self.assertEqual(result, {"duplicate_links": 0, "disputed": 1})
        dedupe.run({first.pk, second.pk})
        item = ReviewItem.objects.get(kind="duplicate")
        self.assertEqual(item.key, "duplicate:house:a|house:b")
        self.assertEqual((item.property, item.other), (second, first))
        second.refresh_from_db()
        self.assertIsNone(second.duplicate_of)

    def test_admin_decision_is_respected(self):
        first = self.stored("a")
        second = self.stored("b", floors_total=12)
        ReviewItem.objects.create(kind="duplicate", key="duplicate:house:a|house:b", status="rejected")
        self.assertEqual(dedupe.run({first.pk, second.pk})["disputed"], 0)
        ReviewItem.objects.filter(kind="duplicate").update(status="confirmed")
        dedupe.run({second.pk})
        second.refresh_from_db()
        self.assertEqual(second.duplicate_of, first)

    def test_duplicates_are_promoted_when_original_goes_away(self):
        first = self.stored("a")
        second = self.stored("b", price=71000)
        third = self.stored("c", price=70500)
        dedupe.run({first.pk, second.pk, third.pk})
        Property.objects.filter(pk=first.pk).update(is_active=False)
        dedupe.run(set())
        second.refresh_from_db()
        third.refresh_from_db()
        self.assertIsNone(second.duplicate_of)
        self.assertEqual(third.duplicate_of, second)


class CleanDayTests(NoNetworkCase):
    def rejected_records(self):
        placeholder = settings.GEO_PLACEHOLDERS[0]
        return [
            house_payload(101, address="Ахунбаева", number=None),  # без номера дома
            house_payload(102, address="Джал", number=None),  # адрес из района
            house_payload(103, address="", number=None),  # координаты без адреса
            house_payload(104, address="Киевская", number="96", lat=settings.CITY_CENTER[0], lng=settings.CITY_CENTER[1]),
            house_payload(105, address="Киевская", number="97", lat=placeholder[0], lng=placeholder[1]),
            house_payload(106, address="Киевская", number="98", lat=42.49, lng=78.39),
            house_payload(107, address="рядом с Вефой", number=None),
            house_payload(108, usd=None, kgs=None, square=None),
        ]

    def good_records(self, count=3):
        return [house_payload(i, number=str(10 + i), lat=POINT[0] + i * 0.002, lng=POINT[1] + i * 0.003,
                              floor=i, usd=60000 + i * 9000, square=50 + i * 11) for i in range(1, count + 1)]

    def test_address_rule_in_property_silver_and_journal(self):
        GeoCache.objects.create(query="Киевская, 99, Бишкек", found=True, lat=POINT[0] + 0.01, lng=POINT[1], precision="exact")
        mismatch = house_payload(109, number="99")
        bad = self.rejected_records() + [mismatch]
        self.bronze(self.good_records() + bad)
        result = cleaning.clean_day(DAY, network=False)
        self.assertEqual(result["accepted"], 3)
        bad_ids = {str(r["id"]) for r in bad}
        self.assertFalse(Property.objects.filter(external_id__in=bad_ids).exists())
        silver = lake.read_silver(DAY)
        self.assertEqual(len(silver), 3)
        self.assertFalse(set(silver["external_id"]) & bad_ids)
        journal = dict(RejectedListing.objects.values_list("external_id", "reason"))
        self.assertEqual(set(journal), bad_ids)
        self.assertEqual(journal["101"], "no_house_number")
        self.assertEqual(journal["102"], "no_address")
        self.assertEqual(journal["103"], "no_address")
        self.assertEqual(journal["104"], "placeholder_coords")
        self.assertEqual(journal["105"], "placeholder_coords")
        self.assertEqual(journal["106"], "outside_city")
        self.assertEqual(journal["107"], "no_address")
        self.assertEqual(journal["108"], "no_price_area")
        self.assertEqual(journal["109"], "geo_mismatch")
        item = ReviewItem.objects.get(kind="address")
        self.assertEqual(item.key, "address:house:109")
        self.assertIsNone(item.property)
        self.assertEqual(item.payload["fields"]["street"], "Киевская")
        self.assertGreater(item.payload["distance_m"], settings.GEO_MAX_DISCREPANCY_M)
        self.assertEqual(result["reasons"]["geo_mismatch"], 1)
        rejected = RejectedListing.objects.get(external_id="103")
        self.assertEqual((rejected.lat, rejected.lng), POINT)  # координаты остаются только в журнале

    def test_repeat_run_changes_nothing(self):
        GeoCache.objects.create(query="Киевская, 99, Бишкек", found=True, lat=POINT[0] + 0.01, lng=POINT[1], precision="exact")
        records = self.good_records(4) + self.rejected_records() + [house_payload(109, number="99"), house_payload(301, district=0)]
        twin = dict(records[0], id=400, phones=["+996 700 999 999"], all_phones=[])
        self.bronze(records + [twin])

        def counts():
            return (Property.objects.count(), RejectedListing.objects.count(), ReviewItem.objects.count(),
                    len(lake.read_silver(DAY)), Property.objects.filter(duplicate_of__isnull=False).count(),
                    sum(Property.objects.values_list("price_drops", flat=True)))
        cleaning.clean_day(DAY, network=False)
        first = counts()
        self.assertGreater(first[0], 3)
        snapshot = list(Property.objects.order_by("pk").values())
        second_result = cleaning.clean_day(DAY, network=False)
        self.assertEqual(counts(), first)
        self.assertEqual(second_result["new"], 0)
        self.assertEqual(second_result["updated"], 0)
        after = list(Property.objects.order_by("pk").values())
        for row in (*snapshot, *after):
            row.pop("updated_at")
        self.assertEqual(snapshot, after)

    def test_silver_has_agreed_columns(self):
        self.bronze(self.good_records())
        cleaning.clean_day(DAY, network=False)
        silver = lake.read_silver(DAY)
        self.assertEqual(list(silver.columns), cleaning.SILVER_COLUMNS)
        prop = Property.objects.get(external_id="1")
        row = silver[silver["external_id"] == "1"].iloc[0]
        self.assertEqual(row["property_id"], prop.pk)
        self.assertEqual(row["city"], "Бишкек")
        self.assertEqual(row["hex_r9"], prop.hex_r9)
        self.assertEqual(row["geo_precision"], "exact")
        self.assertEqual(row["first_seen_at"].date(), DAY)

    def test_silver_of_other_source_survives(self):
        self.bronze([house_payload(1)])
        self.bronze([lalafo_payload(2)], source="lalafo")
        cleaning.clean_day(DAY, network=False)
        self.assertEqual(sorted(lake.read_silver(DAY)["source"]), ["house", "lalafo"])
        cleaning.clean_day(DAY, sources=["house"], network=False)
        self.assertEqual(sorted(lake.read_silver(DAY)["source"]), ["house", "lalafo"])

    def test_price_drop_counted_once_and_rate_is_not_a_drop(self):
        self.bronze([house_payload(1, usd=70000), house_payload(2, number="7", kgs=5_600_000, currency_id=1, lat=POINT[0] + 0.01)])
        FactMacro.objects.create(date=dim_date(DAY), usd_kgs=80.0)
        cleaning.clean_day(DAY, network=False)
        next_day = DAY + timedelta(days=1)
        self.bronze([house_payload(1, usd=65000), house_payload(2, number="7", kgs=5_600_000, currency_id=1, lat=POINT[0] + 0.01)],
                    day=next_day)
        FactMacro.objects.create(date=dim_date(next_day), usd_kgs=90.0)  # доллар подорожал, цена в сомах та же
        cleaning.clean_day(next_day, network=False)
        cleaning.clean_day(next_day, network=False)
        first, second = Property.objects.get(external_id="1"), Property.objects.get(external_id="2")
        self.assertEqual((first.price_drops, first.price_usd), (1, 65000))
        self.assertEqual(second.price_drops, 0)
        self.assertAlmostEqual(second.price_usd, 5_600_000 / 90, places=1)

    def test_last_seen_and_going_inactive(self):
        self.bronze([house_payload(1), house_payload(2, number="7", lat=POINT[0] + 0.01)])
        cleaning.clean_day(DAY, network=False)
        for days, active in ((3, True), (4, False)):
            day = DAY + timedelta(days=days)
            self.bronze([house_payload(2, number="7", lat=POINT[0] + 0.01)], day=day)
            cleaning.clean_day(day, network=False)
            self.assertEqual(Property.objects.get(external_id="1").is_active, active, days)
        kept = Property.objects.get(external_id="2")
        self.assertEqual(kept.last_seen_at.astimezone().date(), DAY + timedelta(days=4))
        self.assertEqual(kept.first_seen_at, cleaning.noon(DAY))
        comeback = DAY + timedelta(days=5)
        self.bronze([house_payload(1)], day=comeback)
        cleaning.clean_day(comeback, network=False)
        self.assertTrue(Property.objects.get(external_id="1").is_active)

    def test_failed_source_does_not_lose_listings(self):
        self.bronze([house_payload(1)])
        cleaning.clean_day(DAY, network=False)
        result = cleaning.clean_day(DAY + timedelta(days=10), network=False)  # bronze за этот день нет
        self.assertEqual(result["bronze"], 0)
        self.assertTrue(Property.objects.get(external_id="1").is_active)

    def test_older_date_does_not_roll_back(self):
        self.bronze([house_payload(1, usd=70000)])
        later = DAY + timedelta(days=2)
        self.bronze([house_payload(1, usd=60000)], day=later)
        cleaning.clean_day(later, network=False)
        cleaning.clean_day(DAY, network=False)
        prop = Property.objects.get(external_id="1")
        self.assertEqual(prop.price_usd, 60000)
        self.assertEqual(prop.last_seen_at, cleaning.noon(later))
        self.assertEqual(len(lake.read_silver(DAY)), 1)

    def test_outliers(self):
        records = [house_payload(i, number=str(i), lat=POINT[0] + i * 0.001, usd=60000 + i * 500, floor=i % 9 + 1, square=60 + i)
                   for i in range(1, 15)]
        records += [house_payload(50, number="50", lat=POINT[0] + 0.02, usd=800000, square=62),
                    house_payload(51, number="51", lat=POINT[0] + 0.03, usd=6000, square=63)]
        self.bronze(records)
        cleaning.clean_day(DAY, network=False)
        self.assertEqual(set(Property.objects.filter(is_outlier=True).values_list("external_id", flat=True)), {"50", "51"})
        self.assertEqual(Property.objects.filter(is_outlier=True).count(), 2)
        silver = lake.read_silver(DAY)
        self.assertEqual(int(silver["is_outlier"].sum()), 2)

    def test_small_group_has_no_outliers(self):
        records = [house_payload(i, number=str(i), lat=POINT[0] + i * 0.001, usd=60000 + i * 500, floor=i, square=60 + i) for i in range(1, 11)]
        records.append(house_payload(50, number="50", lat=POINT[0] + 0.02, usd=800000, square=62))
        self.bronze(records)
        cleaning.clean_day(DAY, network=False)
        self.assertFalse(Property.objects.filter(is_outlier=True).exists())

    def test_rent_and_sale_are_separate_groups(self):
        sale = [house_payload(i, number=str(i), lat=POINT[0] + i * 0.001, usd=70000 + i * 100, floor=i % 9 + 1, square=60 + i) for i in range(1, 14)]
        rent = [house_payload(i, number=str(i), lat=POINT[0] - i * 0.001, usd=500 + i, floor=i % 9 + 1, square=60 + i, type_id=2) for i in range(100, 113)]
        self.bronze(sale + rent)
        cleaning.clean_day(DAY, network=False)
        self.assertFalse(Property.objects.filter(is_outlier=True).exists())

    def test_geo_suspect(self):
        same_point = [house_payload(i, number=str(10 + i), floor=i, square=50 + i * 5, usd=60000 + 7000 * i) for i in range(1, 5)]
        one_house = [house_payload(i, address="Токтогула", number="5", lat=POINT[0] + 0.01, floor=i, square=50 + i * 5, usd=60000 + 7000 * i)
                     for i in range(10, 14)]
        self.bronze(same_point + one_house)
        cleaning.clean_day(DAY, network=False)
        flagged = set(Property.objects.filter(geo_suspect=True).values_list("external_id", flat=True))
        self.assertEqual(flagged, {"1", "2", "3", "4"})  # четыре квартиры одного дома подозрений не вызывают
        self.assertEqual(int(lake.read_silver(DAY)["geo_suspect"].sum()), 4)
        self.assertEqual(selectors.clean_qs().count(), 4)

    def test_unknown_district_goes_to_queue_once(self):
        self.bronze([lalafo_payload(1, district="Вымышленный массив"), lalafo_payload(2, district="Вымышленный массив", lat=42.83)],
                    source="lalafo")
        cleaning.clean_day(DAY, network=False)
        cleaning.clean_day(DAY, network=False)
        item = ReviewItem.objects.get(kind="district")
        self.assertEqual(item.key, "district:вымышленный массив")
        self.assertEqual(item.payload["raw"], "Вымышленный массив")
        self.assertEqual(Property.objects.get(external_id="1").district, "")
        self.assertEqual(Property.objects.get(external_id="1").district_raw, "Вымышленный массив")

    def test_admin_alias_resolves_district(self):
        self.bronze([house_payload(1)])
        cleaning.clean_day(DAY, network=False)
        self.assertFalse(ReviewItem.objects.filter(kind="district").exists())  # номер района не название
        self.assertEqual(Property.objects.get(external_id="1").district, "")
        row = District.objects.get(name="Джал")
        row.aliases = row.aliases + ["micro_district:171"]
        row.save()
        cleaning.clean_day(DAY, network=False)
        self.assertEqual(Property.objects.get(external_id="1").district, "Джал")

    def test_parser_failure_is_journaled(self):
        self.bronze([{"id": 9, "prices": "не список"}])
        result = cleaning.clean_day(DAY, network=False)
        self.assertEqual(result["rejected"], 1)
        self.assertEqual(RejectedListing.objects.get(external_id="9").reason, "bad_record")

    def test_daily_rent_is_journaled(self):
        self.bronze([house_payload(9, type_id=2, usd=40, square=50, rental_term=2)])
        cleaning.clean_day(DAY, network=False)
        journal = RejectedListing.objects.get(external_id="9")
        self.assertEqual(journal.reason, "bad_record")
        self.assertIn("Посуточная", journal.detail)

    def test_existing_listing_goes_off_map_on_mismatch(self):
        self.bronze([house_payload(1)])
        cleaning.clean_day(DAY, network=False)
        GeoCache.objects.create(query="Киевская, 95, Бишкек", found=True, lat=POINT[0] + 0.01, lng=POINT[1], precision="exact")
        next_day = DAY + timedelta(days=1)
        self.bronze([house_payload(1)], day=next_day)
        cleaning.clean_day(next_day, network=False)
        prop = Property.objects.get(external_id="1")
        self.assertFalse(prop.is_active)
        self.assertIsNone(prop.lat)
        self.assertEqual(prop.geo_precision, "none")
        self.assertEqual(ReviewItem.objects.get(kind="address").property, prop)
        self.assertEqual(len(lake.read_silver(next_day)), 0)
        self.assertEqual(list(lake.read_silver(next_day).columns), cleaning.SILVER_COLUMNS)

    def test_confirmed_point_is_accepted(self):
        GeoCache.objects.create(query="Киевская, 95, Бишкек", found=True, lat=POINT[0] + 0.01, lng=POINT[1], precision="exact")
        self.bronze([house_payload(1)])
        cleaning.clean_day(DAY, network=False)
        self.assertFalse(Property.objects.exists())
        ReviewItem.objects.filter(kind="address").update(status="confirmed")
        cleaning.clean_day(DAY, network=False)
        self.assertEqual(Property.objects.get(external_id="1").lat, POINT[0])
        self.assertFalse(RejectedListing.objects.exists())

    def test_manual_point_is_kept(self):
        self.bronze([house_payload(1)])
        cleaning.clean_day(DAY, network=False)
        Property.objects.update(lat=42.86, lng=74.62, geo_source="manual")
        GeoCache.objects.create(query="Киевская, 95, Бишкек", found=True, lat=POINT[0] + 0.01, lng=POINT[1], precision="exact")
        cleaning.clean_day(DAY, network=False)
        prop = Property.objects.get(external_id="1")
        self.assertEqual((prop.lat, prop.lng, prop.geo_source, prop.is_active), (42.86, 74.62, "manual", True))
        self.assertEqual(lake.read_silver(DAY).iloc[0]["lat"], 42.86)

    def test_geocoder_used_for_missing_coordinates(self):
        answer = mock.Mock()
        answer.json.return_value = [{"lat": "42.8701", "lon": "74.6011", "addresstype": "building", "address": {"house_number": "95"}}]
        answer.raise_for_status.return_value = None
        with mock.patch("realty.geo.requests.get", return_value=answer) as get, mock.patch("realty.geo.time.sleep"):
            self.bronze([house_payload(1, lat=None, lng=None, micro_district=None)])
            cleaning.clean_day(DAY)
            cleaning.clean_day(DAY)
        self.assertEqual(get.call_count, 1)
        prop = Property.objects.get(external_id="1")
        self.assertEqual((prop.geo_source, prop.lat), ("nominatim", 42.8701))
        self.assertIsNotNone(prop.geo_checked_at)

    def test_only_exact_is_created(self):
        self.bronze(self.good_records(5))
        cleaning.clean_day(DAY, network=False)
        self.assertEqual(set(Property.objects.values_list("geo_precision", flat=True)), {"exact"})

    def test_5000_records_under_20_seconds(self):
        records = []
        for i in range(5000):
            address = "Вымышленная" if i % 5 else ""
            records.append(house_payload(i + 1, address=address, number=str(i % 900 + 1), lat=42.80 + (i % 137) * 0.001,
                                         lng=74.50 + (i % 211) * 0.001, usd=50000 + i % 700 * 100, square=40 + i % 90,
                                         floor=i % 12 + 1, rooms=i % 4 + 1))
        self.bronze(records)
        started = clock.perf_counter()
        result = cleaning.clean_day(DAY, network=False)
        elapsed = clock.perf_counter() - started
        self.assertGreater(result["accepted"], 3900)  # пятая часть без адреса, несколько точек попали на заглушки
        self.assertGreater(result["rejected"], 1000)
        self.assertLess(elapsed, 20)


class ScrubTests(TestCase):
    def test_house_personal_data_is_removed(self):
        clean = base.scrub(house_payload(1))
        text = json.dumps(clean, ensure_ascii=False)
        for secret in ("700 000 111", "0700", "Вымышленный Продавец", "avatar.jpg", "a.jpg", "реклама", "тест"):
            self.assertNotIn(secret, text)
        for key in ("phones", "all_phones", "user_id", "user_name", "user_image", "user_hash", "images", "banner",
                    "mortgage_data", "credit"):
            self.assertNotIn(key, clean)
        self.assertEqual(len(clean["phone_hash"]), 64)
        self.assertIn("[телефон]", clean["description"])
        self.assertEqual(clean["address"], "Киевская")  # остальное не тронуто

    def test_lalafo_personal_data_is_removed(self):
        clean = base.scrub(lalafo_payload(1))
        text = json.dumps(clean, ensure_ascii=False)
        for secret in ("555000222", "555 000 222", "Вымышленный\"", "x.jpg"):
            self.assertNotIn(secret, text)
        for key in ("mobile", "user", "user_id", "user_ids", "images"):
            self.assertNotIn(key, clean)
        self.assertIn("ул. Сагымбая Манасчы 290", clean["description"])

    def test_phones_in_text_are_masked(self):
        for text in ("Звоните 0555 123 456", "тел: +996 (700) 12-34-56", "WhatsApp 996555123456", "555 123 456"):
            self.assertNotRegex(base.scrub({"id": 1, "description": text})["description"], r"\d{2}", text)
        kept = "ул. Горького 7, 3 комнаты, 65 м², цена 85 000 $, год 2020"
        self.assertEqual(base.scrub({"id": 1, "description": kept})["description"], kept)

    def test_phones_with_unusual_separators_are_masked(self):
        for text in ("0555/123/456", "+996//555\\12\\34\\56//", "0555 / 12 / 34 / 56", "wa.me/996555123456"):
            self.assertNotRegex(base.scrub({"id": 1, "description": text})["description"], r"\d{2}", text)
        for text in ("дом 21/6, этаж 5/12", "Токомбаева 21/6", "серия 106, цена 1500 за м²"):
            self.assertEqual(base.scrub({"id": 1, "description": text})["description"], text)

    def test_seller_identity_is_removed(self):
        clean = base.scrub({"id": 1, "dealer_name": "Имя", "dealer_slug": "imya", "dealer_image": "a", "dealer_type": "agent",
                            "dealer_address": "Адрес офиса", "dealer_whatsapp": "x", "cadastre_number": "1"})
        self.assertEqual(sorted(clean), ["dealer_type", "id", "phone_hash"])

    def test_nested_data_is_removed(self):
        clean = base.scrub({"id": 1, "seller": {"username": "x", "user": {"id": 1}, "phone": "0555123456", "city": "Бишкек"}})
        self.assertEqual(clean["seller"], {"city": "Бишкек"})

    def test_hash_is_salted_and_format_independent(self):
        same = {base.phone_hash(p) for p in ("+996 555 12-34-56", "0555 123456", "996555123456")}
        self.assertEqual(len(same), 1)
        with override_settings(PHONE_HASH_SALT="другая соль"):
            self.assertNotIn(base.phone_hash("0555123456"), same)
        self.assertEqual(base.phone_hash(None), "")
        self.assertEqual(base.scrub({"id": 1})["phone_hash"], "")


class ParserTests(TestCase):
    def assertFields(self, raw, expected):
        for name, value in expected.items():
            self.assertEqual(getattr(raw, name), value, f"Поле не найдено или разобрано неверно: {name}")

    def test_house_page_is_unwrapped(self):
        quoted = house_payload(1, description='Цитата "в кавычках"\nи перенос')
        records = house.extract_records(next_f_page([quoted, house_payload(2), quoted]))
        self.assertEqual([r["id"] for r in records], [1, 2])
        self.assertEqual(records[0]["description"], 'Цитата "в кавычках"\nи перенос')

    def test_house_page_without_records_or_with_bad_chunk(self):
        self.assertEqual(house.extract_records("<html></html>"), [])
        page = '<script>self.__next_f.push([1,"\\u00"])</script>' + next_f_page([house_payload(3)])
        self.assertEqual([r["id"] for r in house.extract_records(page)], [3])
        self.assertEqual(house.extract_records('<script>self.__next_f.push([1,"{\\"id\\":1,\\"region\\":1}"])</script>'), [])

    def test_house_fields(self):
        raw = house.parse(base.scrub(house_payload(7, address="Фрунзе", number="571", usd=81600, square=51, rooms=1, floor=12, floors=12)))
        self.assertFields(raw, {
            "source": "house", "external_id": "7", "url": "https://www.house.kg/details/vymyshlennyi-7",
            "deal_type": "sale", "property_type": "apartment", "price": 81600, "currency": "USD", "area": 51, "rooms": 1,
            "floor": 12, "floors_total": 12, "condition": "euro", "material": "monolith", "series": "элитка",
            "year_built": 2020, "district_raw": "micro_district:171", "address_raw": "Фрунзе", "house_number_raw": "571",
            "lat": POINT[0], "lng": POINT[1], "published_at": "2026-01-15T09:30:00", "daily_rent": False})
        self.assertEqual(len(raw.phone_hash), 64)
        self.assertEqual(raw.title, "1-комн. квартира, 51 м²")

    def test_house_variants(self):
        rent_som = house.parse(house_payload(1, type_id=2, currency_id=1, kgs=60000, usd=685, category=2, material=9, building_type=None))
        self.assertFields(rent_som, {"deal_type": "rent", "property_type": "house", "price": 60000, "currency": "KGS", "material": "block"})
        daily = house.parse(house_payload(2, type_id=2, rental_term=2))
        self.assertTrue(daily.daily_rent)
        unknown = house.parse(house_payload(3, type_id=9, category=9, condition=None, serie=None))
        self.assertFields(unknown, {"deal_type": "", "property_type": "", "condition": "unknown", "series": ""})
        no_id = house_payload(4)
        del no_id["id"]
        with self.assertRaises(KeyError):
            house.parse(no_id)

    def test_house_iter_payloads_stops_on_empty_or_repeated_page(self):
        pages = [next_f_page([house_payload(1), house_payload(2)]), next_f_page([house_payload(2), house_payload(3)]),
                 next_f_page([house_payload(3)]), next_f_page([house_payload(9)])]
        fetcher = mock.Mock()
        fetcher.get.side_effect = [mock.Mock(text=p) for p in pages]
        ids = [r["id"] for r in house.iter_payloads("sale", "apartment", 10, fetcher)]
        self.assertEqual(ids, [1, 2, 3])
        self.assertEqual(fetcher.get.call_count, 3)
        url, kwargs = fetcher.get.call_args_list[0].args[0], fetcher.get.call_args_list[0].kwargs
        self.assertEqual(url, "https://www.house.kg/kupit-kvartiru")
        self.assertEqual(kwargs["params"], {"region": 1, "town": 2, "page": 1})

    def test_house_commercial_is_not_collected(self):
        with self.assertRaises(KeyError):
            list(house.iter_payloads("sale", "commercial", 1, mock.Mock()))

    def test_lalafo_fields(self):
        raw = lalafo.parse(base.scrub(lalafo_payload(5)))
        self.assertFields(raw, {
            "source": "lalafo", "external_id": "5", "url": "https://lalafo.kg/bishkek/ads/vymyshlennoe-5",
            "deal_type": "sale", "property_type": "apartment", "price": 90000, "currency": "USD", "area": 65.0, "rooms": 2,
            "floor": 5, "floors_total": None, "condition": "euro", "series": "элитка", "district_raw": "Асанбай мкр",
            "address_raw": "Сагымбая Манасчы 290", "lat": 42.8201, "lng": 74.6222})
        self.assertTrue(raw.published_at.startswith("2026-01-01"))
        self.assertEqual(len(raw.phone_hash), 64)

    def test_lalafo_false_addresses_are_not_taken(self):
        for text in ("Продаётся 2", "Продление 1 час-300", "Хорошая квартира"):
            self.assertEqual(lalafo.parse(lalafo_payload(1, description=text)).address_raw, "", text)

    def test_lalafo_other_categories_have_no_deal(self):
        raw = lalafo.parse(lalafo_payload(1, category_id=2045))
        self.assertEqual((raw.deal_type, raw.property_type), ("", ""))
        self.assertEqual(validator.validate(raw, day=DAY, rate=87.5, geocache={}).reason, "bad_record")

    def test_lalafo_iter_payloads(self):
        fetcher = mock.Mock()
        fetcher.get.side_effect = [mock.Mock(json=mock.Mock(return_value={"items": [lalafo_payload(1)], "_meta": {}})),
                                   mock.Mock(json=mock.Mock(return_value={"items": [], "_meta": {}}))]
        self.assertEqual([r["id"] for r in lalafo.iter_payloads("sale", "apartment", 5, fetcher)], [1])
        kwargs = fetcher.get.call_args_list[0].kwargs
        self.assertEqual(kwargs["params"]["category_id"], 2046)
        self.assertEqual(kwargs["params"]["city_id"], 103184)
        self.assertEqual(kwargs["headers"]["country-id"], "12")

    def test_lalafo_rent_is_not_collected_until_checked(self):
        self.assertEqual(list(lalafo.SECTIONS), [("sale", "apartment")])

    def test_rawlisting_goes_through_common_validator(self):
        accepted = validator.validate(lalafo.parse(base.scrub(lalafo_payload(5))), day=DAY, rate=87.5, geocache={})
        self.assertEqual(accepted.status, "accepted")
        self.assertEqual(accepted.fields["district"], "Асанбай")
        self.assertEqual(accepted.fields["address"], "Сагымбая Манасчы 290")
        placeholder = settings.GEO_PLACEHOLDERS[0]
        refused = validator.validate(lalafo.parse(base.scrub(lalafo_payload(6, lat=placeholder[0], lng=placeholder[1]))),
                                     day=DAY, rate=87.5, geocache={})
        self.assertEqual(refused.reason, "placeholder_coords")


class FetcherTests(TestCase):
    def test_header_and_pause(self):
        response = mock.Mock(raise_for_status=mock.Mock(return_value=None))
        with override_settings(SCRAPE_DELAY_SEC=2.0, ENABLED_SOURCES=["house"]), \
                mock.patch("requests.sessions.Session.get", return_value=response) as get, \
                mock.patch("realty.scrapers.base.time") as fake_time:
            moments = iter([100.0, 100.0, 100.5, 100.5, 103.0, 103.0])
            fake_time.monotonic.side_effect = lambda: next(moments)
            fetcher = base.Fetcher()
            self.assertEqual(fetcher.session.headers["User-Agent"], settings.PROJECT_UA)
            fetcher._last = 100.0  # только что был запрос
            fetcher.get("https://www.house.kg/kupit-kvartiru")
            fake_time.sleep.assert_called_once_with(2.0)
            fetcher.get("https://www.house.kg/kupit-kvartiru")  # прошло 0,5 с из 2 с
            fake_time.sleep.assert_called_with(1.5)
        self.assertEqual(get.call_count, 2)

    def test_disabled_site_is_refused_without_request(self):
        with override_settings(ENABLED_SOURCES=[]), mock.patch("requests.sessions.Session.get") as get:
            for url in ("https://www.house.kg/kupit-kvartiru", "https://lalafo.kg/api/search/v3/feed/search"):
                with self.assertRaises(PermissionError):
                    base.Fetcher().get(url)
        get.assert_not_called()

    def test_retries_with_growing_pause(self):
        ok = mock.Mock(raise_for_status=mock.Mock(return_value=None))
        with override_settings(ENABLED_SOURCES=["house"], SCRAPE_DELAY_SEC=0), \
                mock.patch("requests.sessions.Session.get", side_effect=[requests.ConnectionError(), requests.ConnectionError(), ok]) as get, \
                mock.patch("realty.scrapers.base.time.sleep") as sleep:
            self.assertIs(base.Fetcher().get("https://www.house.kg/x"), ok)
            self.assertEqual(get.call_count, 3)
            self.assertEqual([c.args[0] for c in sleep.call_args_list if c.args[0] >= 1], list(base.RETRY_PAUSES_SEC))
        with override_settings(ENABLED_SOURCES=["house"], SCRAPE_DELAY_SEC=0), \
                mock.patch("requests.sessions.Session.get", side_effect=requests.ConnectionError()), \
                mock.patch("realty.scrapers.base.time.sleep"), self.assertRaises(requests.ConnectionError):
            base.Fetcher().get("https://www.house.kg/x")



class IngestTests(NoNetworkCase):
    def fake_source(self, module, records):
        patcher = mock.patch.object(module, "iter_payloads", side_effect=lambda *a, **k: iter(records))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_disabled_source_is_refused_without_network(self):
        with override_settings(ENABLED_SOURCES=[]):
            with self.assertRaises(CommandError) as caught:
                call_command("ingest", "--source=house", "--date=2026-03-10")
            text = str(caught.exception)
            self.assertIn("12.3", text)
            self.assertIn("14.1", text)
            self.assertIn("GEODOM_SOURCES", text)
            with self.assertRaises(CommandError) as caught:
                call_command("ingest", "--source=lalafo")
            self.assertIn("2.21", str(caught.exception))
            with self.assertRaises(CommandError) as caught:
                call_command("ingest")
            self.assertIn("2.22.2", str(caught.exception))
        self.network.assert_not_called()
        self.assertEqual(lake.read_bronze("house", DAY), [])
        run = PipelineRun.objects.filter(task="ingest", source="house").first()
        self.assertEqual(run.status, "failed")
        self.assertIn("GEODOM_SOURCES", run.message)

    def test_all_with_one_enabled_runs_only_it(self):
        self.fake_source(house, [house_payload(1)])
        lalafo_source = self.fake_source(lalafo, [lalafo_payload(2)])
        with override_settings(ENABLED_SOURCES=["house"]):
            call_command("ingest", "--date=2026-03-10", "--deal=sale", "--type=apartment", stdout=mock.Mock())
        lalafo_source.assert_not_called()
        self.assertEqual(len(lake.read_bronze("house", DAY)), 1)
        self.assertEqual(lake.read_bronze("lalafo", DAY), [])

    def test_bronze_is_scrubbed(self):
        self.fake_source(house, [house_payload(1)])
        with override_settings(ENABLED_SOURCES=["house"]):
            call_command("ingest", "--source=house", "--date=2026-03-10", "--deal=sale", "--type=apartment", stdout=mock.Mock())
        payload = lake.read_bronze("house", DAY)[0]["payload"]
        self.assertNotIn("phones", payload)
        self.assertNotIn("user_name", payload)
        self.assertEqual(len(payload["phone_hash"]), 64)
        self.assertEqual(PipelineRun.objects.get(task="ingest", source="house").rows, 1)

    def test_volume_drop_is_suspicious(self):
        day2 = DAY + timedelta(days=1)
        records = [house_payload(i) for i in range(1, 11)]
        source = self.fake_source(house, records)
        with override_settings(ENABLED_SOURCES=["house"]):
            call_command("ingest", "--source=house", "--date=2026-03-10", "--deal=sale", "--type=apartment", stdout=mock.Mock())
            source.side_effect = lambda *a, **k: iter(records[:4])
            with self.assertRaises(CommandError) as caught:
                call_command("ingest", "--source=house", "--date=2026-03-11", "--deal=sale", "--type=apartment", stdout=mock.Mock())
        self.assertIn("поток остановлен", str(caught.exception))
        run = PipelineRun.objects.filter(task="ingest", source="house").order_by("-pk").first()
        self.assertEqual((run.status, run.rows), ("suspicious", 4))
        self.assertEqual(lake.read_bronze("house", day2), [])  # очистка эти записи не увидит
        self.assertEqual(len(lake.read_bronze("house", day2, part="suspicious")), 4)

    def test_half_of_volume_is_still_fine(self):
        records = [house_payload(i) for i in range(1, 11)]
        source = self.fake_source(house, records)
        with override_settings(ENABLED_SOURCES=["house"]):
            call_command("ingest", "--source=house", "--date=2026-03-10", "--deal=sale", "--type=apartment", stdout=mock.Mock())
            source.side_effect = lambda *a, **k: iter(records[:5])
            call_command("ingest", "--source=house", "--date=2026-03-11", "--deal=sale", "--type=apartment", stdout=mock.Mock())
        self.assertEqual(PipelineRun.objects.filter(status="success", task="ingest").count(), 2)

    def test_one_failure_does_not_stop_the_other(self):
        broken = self.fake_source(house, [])
        broken.side_effect = RuntimeError("сайт сломался")
        self.fake_source(lalafo, [lalafo_payload(2)])
        with override_settings(ENABLED_SOURCES=["house", "lalafo"]):
            with self.assertRaises(CommandError) as caught:
                call_command("ingest", "--date=2026-03-10", "--deal=sale", "--type=apartment", stdout=mock.Mock(), stderr=mock.Mock())
        self.assertIn("сайт сломался", str(caught.exception))
        self.assertEqual(len(lake.read_bronze("lalafo", DAY)), 1)
        self.assertEqual(PipelineRun.objects.get(source="house", task="ingest").status, "failed")
        self.assertEqual(PipelineRun.objects.get(source="lalafo", task="ingest").status, "success")

    def test_real_collection_refuses_to_mix_with_demo(self):
        Property.objects.create(source="demo", external_id="demo-1", deal_type="sale", price_usd=1, area=1, price_per_m2=1)
        source = self.fake_source(house, [house_payload(1)])
        with override_settings(ENABLED_SOURCES=["house"]), self.assertRaises(CommandError):
            call_command("ingest", "--source=house", "--date=2026-03-10")
        source.assert_not_called()

    def test_sections_are_merged_within_a_day(self):
        source = self.fake_source(house, [house_payload(1)])
        with override_settings(ENABLED_SOURCES=["house"]):
            call_command("ingest", "--source=house", "--date=2026-03-10", "--deal=sale", "--type=apartment", stdout=mock.Mock())
            source.side_effect = lambda *a, **k: iter([house_payload(2, type_id=2, usd=500)])
            call_command("ingest", "--source=house", "--date=2026-03-10", "--deal=rent", "--type=apartment", stdout=mock.Mock())
        self.assertEqual({r["external_id"] for r in lake.read_bronze("house", DAY)}, {"1", "2"})


class GeocheckTests(NoNetworkCase):
    def prepare(self):
        self.bronze([house_payload(1), house_payload(2, number="7", lat=POINT[0] + 0.01)])
        cleaning.clean_day(DAY, network=False)

    def test_mismatch_goes_off_map_and_to_queue(self):
        self.prepare()
        far = {"found": True, "lat": POINT[0] + 0.01, "lng": POINT[1], "precision": "exact"}
        near = {"found": True, "lat": POINT[0] + 0.0101, "lng": POINT[1], "precision": "exact"}
        with mock.patch("realty.geo.geocode", side_effect=[near, far]):
            call_command("geocheck", "--date=2026-03-11", stdout=mock.Mock())
        far_prop = Property.objects.get(external_id="1")
        near_prop = Property.objects.get(external_id="2")
        self.assertFalse(far_prop.is_active)
        self.assertIsNone(far_prop.lat)
        self.assertEqual(far_prop.geo_precision, "none")
        self.assertGreater(far_prop.geo_distance_m, settings.GEO_MAX_DISCREPANCY_M)
        self.assertIsNotNone(far_prop.geo_checked_at)
        self.assertTrue(near_prop.is_active)
        self.assertIsNotNone(near_prop.geo_checked_at)
        item = ReviewItem.objects.get(kind="address")
        self.assertEqual(item.property, far_prop)
        self.assertEqual(item.payload["card_lat"], POINT[0])
        self.assertEqual(RejectedListing.objects.get(external_id="1").reason, "geo_mismatch")
        self.assertEqual(PipelineRun.objects.get(task="geocheck").rows, 2)

    def mismatch(self):
        self.prepare()
        far = {"found": True, "lat": POINT[0] + 0.01, "lng": POINT[1], "precision": "exact"}
        near = {"found": True, "lat": POINT[0] + 0.0101, "lng": POINT[1], "precision": "exact"}
        with mock.patch("realty.geo.geocode", side_effect=[near, far]):
            call_command("geocheck", "--date=2026-03-11", stdout=mock.Mock())

    def test_dispute_survives_next_clean_until_admin_decides(self):
        self.mismatch()
        # В кэше геокодера ответа нет: без записи в очереди валидатор вернул бы точку на карту.
        cleaning.clean_day(DAY, network=False)
        prop = Property.objects.get(external_id="1")
        self.assertFalse(prop.is_active)
        self.assertIsNone(prop.lat)
        self.assertEqual(RejectedListing.objects.get(external_id="1", seen_on=DAY).reason, "geo_mismatch")
        self.assertEqual(ReviewItem.objects.filter(kind="address").count(), 1)
        self.assertNotIn(prop.pk, set(lake.read_silver(DAY)["property_id"]))
        ReviewItem.objects.filter(kind="address").update(status="confirmed")
        cleaning.clean_day(DAY, network=False)
        prop.refresh_from_db()
        self.assertTrue(prop.is_active)
        self.assertEqual(prop.lat, POINT[0])

    def test_rejected_address_stays_off_map(self):
        self.mismatch()
        ReviewItem.objects.filter(kind="address").update(status="rejected")
        cleaning.clean_day(DAY, network=False)
        self.assertFalse(Property.objects.get(external_id="1").is_active)

    def test_seller_moved_the_point_ends_the_dispute(self):
        self.mismatch()
        self.bronze([house_payload(1, lat=POINT[0] + 0.002), house_payload(2, number="7", lat=POINT[0] + 0.01)])
        cleaning.clean_day(DAY, network=False)
        prop = Property.objects.get(external_id="1")
        self.assertTrue(prop.is_active)
        self.assertEqual(prop.lat, POINT[0] + 0.002)

    def test_demo_is_not_touched(self):
        decision = validator.validate(raw_listing(source="demo", external_id="demo-1"), day=DAY)
        Property.objects.create(**decision.fields, last_seen_at=cleaning.noon(DAY))
        call_command("geocheck", stdout=mock.Mock())
        self.network.assert_not_called()
        self.assertIsNone(Property.objects.get().geo_checked_at)

    def test_limit_and_already_checked(self):
        self.prepare()
        answer = {"found": False, "lat": None, "lng": None, "precision": "none"}
        with mock.patch("realty.geo.geocode", return_value=answer) as geocode:
            call_command("geocheck", "--limit=1", stdout=mock.Mock())
            self.assertEqual(geocode.call_count, 1)
            call_command("geocheck", stdout=mock.Mock())
            self.assertEqual(geocode.call_count, 2)
            call_command("geocheck", stdout=mock.Mock())
            self.assertEqual(geocode.call_count, 2)
        self.assertTrue(all(Property.objects.values_list("is_active", flat=True)))

    def test_unavailable_service_leaves_listings_unchecked(self):
        self.prepare()
        with mock.patch("realty.geo.geocode", return_value=None):
            call_command("geocheck", stdout=mock.Mock())
        self.assertFalse(Property.objects.filter(geo_checked_at__isnull=False).exists())


class SeedDemoTests(NoNetworkCase):
    def test_full_path_small(self):
        call_command("seed_demo", "--n=240", "--months=4", "--seed=7", stdout=mock.Mock())
        self.network.assert_not_called()
        props = Property.objects.all()
        self.assertTrue(props.exists())
        self.assertEqual(set(props.values_list("source", flat=True)), {"demo"})
        self.assertEqual(set(props.values_list("geo_precision", flat=True)), {"exact"})
        self.assertEqual(set(props.values_list("url", flat=True)), {""})
        self.assertTrue(all(x.startswith("demo-") for x in props.values_list("external_id", flat=True)))
        active = props.filter(is_active=True).count()
        self.assertTrue(240 * 0.8 < active < 240 * 1.25, active)

        total = lake.read_bronze("demo", date.today())
        self.assertGreater(len(total), active * 1.1)
        reasons = set(RejectedListing.objects.values_list("reason", flat=True))
        self.assertLessEqual({"no_address", "no_house_number", "placeholder_coords", "outside_city"}, reasons)
        self.assertEqual(set(ReviewItem.objects.values_list("kind", flat=True)), {"address", "district", "duplicate"})
        self.assertTrue(props.filter(price_drops__gt=0).exists())
        self.assertTrue(props.filter(duplicate_of__isnull=False).exists())
        self.assertTrue(props.filter(is_active=False).exists())
        self.assertTrue(FactMacro.objects.filter(source="demo").exists())
        self.assertTrue(FactMaterialPrice.objects.filter(source="demo").exists())
        self.assertTrue(PipelineRun.objects.filter(task="ingest", source="demo", status="success").exists())
        self.assertTrue(GeoCache.objects.filter(query__startswith="demo|").exists())
        self.assertFalse(GeoCache.objects.exclude(query__startswith="demo|").exists())

        with self.assertRaises(CommandError):  # повторно без --clear
            call_command("seed_demo", "--n=10", stdout=mock.Mock())
        call_command("seed_demo", "--clear", "--n=0", stdout=mock.Mock())
        self.assertFalse(Property.objects.exists())
        self.assertFalse(RejectedListing.objects.exists())
        self.assertFalse(ReviewItem.objects.exists())
        self.assertFalse(GeoCache.objects.exists())
        self.assertFalse(FactMacro.objects.exists())
        self.assertEqual(lake.bronze_days("demo"), [])

    def test_refuses_when_real_listings_exist(self):
        Property.objects.create(source="house", external_id="1", deal_type="sale", price_usd=1, area=1, price_per_m2=1)
        with self.assertRaises(CommandError):
            call_command("seed_demo", "--n=10", stdout=mock.Mock())
        with self.assertRaises(CommandError):
            call_command("seed_demo", "--clear", "--n=10", stdout=mock.Mock())
        self.assertTrue(Property.objects.filter(source="house").exists())

    def test_real_series_are_not_overwritten(self):
        FactMacro.objects.create(date=dim_date(DAY), usd_kgs=87.0, source="")
        call_command("seed_demo", "--n=30", "--months=2", stdout=mock.Mock())
        self.assertEqual(list(FactMacro.objects.values_list("usd_kgs", flat=True)), [87.0])


class SelectorTests(NoNetworkCase):
    def setUp(self):
        super().setUp()
        rows = [("a", dict(rooms=1, area=40, price=50000, floor=1, floors_total=9)),
                ("b", dict(rooms=2, area=60, price=80000, floor=5, floors_total=9, lat=42.85, lng=74.58)),
                ("c", dict(rooms=4, area=120, price=200000, floor=9, floors_total=9, lat=42.86, lng=74.59)),
                ("r", dict(rooms=2, area=60, price=600, floor=2, floors_total=9, deal_type="rent", lat=42.84, lng=74.57))]
        for number, (key, values) in enumerate(rows, start=1):
            decision = validator.validate(raw_listing(external_id=key, house_number_raw=str(number), **values), day=DAY)
            self.assertEqual(decision.status, "accepted", decision.detail)
            Property.objects.create(**decision.fields, last_seen_at=cleaning.noon(DAY))

    def ids(self, **filters):
        return set(selectors.base_qs(filters).values_list("external_id", flat=True))

    def test_clean_qs_excludes_flags(self):
        Property.objects.filter(external_id="a").update(is_outlier=True)
        Property.objects.filter(external_id="b").update(geo_suspect=True)
        Property.objects.filter(external_id="r").update(is_active=False)
        Property.objects.filter(external_id="c").update(duplicate_of=Property.objects.get(external_id="a"))
        self.assertFalse(selectors.clean_qs().exists())

    def test_deal_defaults_to_sale(self):
        self.assertEqual(self.ids(), {"a", "b", "c"})
        self.assertEqual(self.ids(deal="rent"), {"r"})
        self.assertEqual(self.ids(deal="all"), {"a", "b", "c", "r"})
        self.assertEqual(set(selectors.base_qs().values_list("external_id", flat=True)), {"a", "b", "c"})

    def test_filters(self):
        self.assertEqual(self.ids(rooms="1,2"), {"a", "b"})
        self.assertEqual(self.ids(rooms="3+"), {"c"})
        self.assertEqual(self.ids(price_min="60000", price_max="100000"), {"b"})
        self.assertEqual(self.ids(area_min=100), {"c"})
        self.assertEqual(self.ids(floor_min=2, floor_max=6), {"b"})
        self.assertEqual(self.ids(not_first="1"), {"b", "c"})
        self.assertEqual(self.ids(not_last="1"), {"a", "b"})
        self.assertEqual(self.ids(bbox="42.84,74.57,42.855,74.585"), {"b"})
        self.assertEqual(self.ids(condition="euro"), set())
        self.assertEqual(self.ids(price_min="мусор", bbox="1,2", rooms="x"), {"a", "b", "c"})
        self.assertEqual(self.ids(min_precision="exact"), {"a", "b", "c"})

    def test_querydict_is_accepted(self):
        from django.http import QueryDict
        query = QueryDict("rooms=1&rooms=2&ptype=apartment&price_max=90000")
        self.assertEqual(set(selectors.base_qs(query).values_list("external_id", flat=True)), {"a", "b"})

    def test_duplicates_are_hidden(self):
        Property.objects.filter(external_id="c").update(duplicate_of=Property.objects.get(external_id="a"))
        self.assertEqual(self.ids(), {"a", "b"})


class AdminTests(TestCase):
    def test_models_are_registered(self):
        for model in (Property, RejectedListing, ReviewItem, District, Landmark, GeoCache):
            self.assertIn(model, admin.site._registry)
        self.assertEqual(admin.site.site_header, "GeoDom: управление")


class DistrictInferenceTests(TestCase):
    def _prop(self, external_id, lat, lng, district="", **extra):
        return Property.objects.create(source="house", external_id=external_id, deal_type="sale", price_usd=1000,
                                       area=10, price_per_m2=100, lat=lat, lng=lng, district=district, **extra)

    def test_district_comes_from_neighbours_and_is_marked_approximate(self):
        for i in range(3):
            self._prop(f"known{i}", 42.8700 + i / 1000, 74.6000, "Центр")
        unknown = self._prop("unknown", 42.8710, 74.6005)
        far = self._prop("far", 42.9400, 74.7400)
        cleaning._infer_districts()
        unknown.refresh_from_db()
        far.refresh_from_db()
        self.assertEqual((unknown.district, unknown.district_approx), ("Центр", True))
        self.assertEqual((far.district, far.district_approx), ("", False))

    def test_approximate_district_is_not_an_example_for_others(self):
        self._prop("known", 42.8700, 74.6000, "Центр")
        self._prop("approx", 42.8700, 74.6100, "Джал", district_approx=True)
        target = self._prop("target", 42.8700, 74.6101)
        cleaning._infer_districts()
        target.refresh_from_db()
        self.assertEqual(target.district, "Центр")


class AddressFromTextFalseMatches(TestCase):
    def test_real_false_matches_from_lalafo(self):
        self.assertNotIn("Не 2", normalize.address_from_text("Продаю 3-к кв в 10 мкрне, 2/4, с ремонтом"))
        self.assertEqual(normalize.address_from_text("Аламедин-1, ул. Салиева, 1-линия"), "")
        self.assertEqual(normalize.address_from_text("ул. Ак-Кайын, 1а (район Кок-Жар)"), "Ак-Кайын 1а")


# --- страницы объявлений и API

def flat(key, lat=42.8745, lng=74.6102, **changes):
    now = timezone.now()
    values = dict(source="house", external_id=str(key), url=f"https://example.org/{key}", deal_type="sale",
                  property_type="apartment", price_usd=60000, area=60, rooms=2, floor=3, floors_total=9,
                  address=f"Киевская {key}", street="Киевская", house_number=str(key), lat=lat, lng=lng,
                  geo_precision="exact", geo_source="card", district="Центр", published_at=now, last_seen_at=now,
                  **(geo.hex_cells(lat, lng) if lat is not None else {}))
    values.update(changes)
    values.setdefault("price_per_m2", values["price_usd"] / values["area"])
    return Property.objects.create(**values)


def snapshot(prop, day, price):
    return FactListingSnapshot.objects.create(
        listing_id=prop.pk, date=dim_date(day), deal_type=prop.deal_type, price_usd=price, area=prop.area,
        price_per_m2=price / prop.area,
        location=DimLocation.objects.get_or_create(city="Бишкек", geo_precision="exact")[0],
        property=DimProperty.objects.get_or_create(property_type="apartment", rooms_group="2", floor_group="средний",
                                                   condition="unknown", material="unknown")[0],
        source=DimSource.objects.get_or_create(code="house", defaults={"name": "house.kg"})[0])


FAR = (42.8450, 74.5600)  # другая сота r8 в городе


class SiteCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)


class MapDataTests(SiteCase):
    def many(self, count, prefix="a", lat=42.8745, lng=74.6102, **changes):
        return [flat(f"{prefix}{i}", lat=lat, lng=lng, **changes) for i in range(count)]

    def test_cell_of_two_is_hidden_and_counted_in_words(self):
        self.many(2)
        data = maps.build({"mode": "both"})
        self.assertIsNone(data["hexes"])
        self.assertTrue(any("меньше трёх" in note for note in data["notes"]))
        self.assertEqual(len(data["points"]), 2)

    def test_cell_of_three_and_four_is_marked_few(self):
        self.many(3)
        for count in (3, 4):
            cache.clear()
            feature = maps.build({"mode": "both"})["hexes"]["features"][0]["properties"]
            self.assertEqual(feature["opacity"], maps.OPACITY_FEW)
            self.assertIn("мало данных", feature["tip"])
            self.assertIn("объявлений мало", feature["popup"])
            self.assertNotIn("Медиана", feature["popup"])
            self.assertIn(f"{count} объявлени", feature["popup"])
            flat(f"more{count}")

    def test_cell_of_five_shows_statistics(self):
        for i, price in enumerate([50000, 60000, 70000, 80000, 90000]):
            flat(f"p{i}", price_usd=price, area=50)
        props = maps.build({"mode": "both"})["hexes"]["features"][0]["properties"]
        self.assertEqual(props["opacity"], maps.OPACITY)
        self.assertIn("5 объявлений", props["popup"])
        self.assertIn(f"Типичная цена {num(1400)} $/м²", props["popup"])
        self.assertIn(f"от {num(1200)} до {num(1600)}", props["popup"])
        self.assertIn("Типичная площадь 50 м²", props["popup"])
        self.assertIn("hex=", props["popup"])

    def test_filters_act_on_cells_and_points_together(self):
        self.many(5, "one", rooms=1)
        self.many(5, "two", lat=FAR[0], lng=FAR[1], rooms=2, price_usd=120000)
        self.many(5, "rent", deal_type="rent", price_usd=600)
        for query, cells, points in (({}, 2, 10), ({"rooms": "1"}, 1, 5), ({"price_min": "100000"}, 1, 5),
                                     ({"price_max": "10"}, 0, 0), ({"deal": "rent"}, 1, 5), ({"ptype": "house"}, 0, 0)):
            data = maps.build({**query, "mode": "both"})
            found = len(data["hexes"]["features"]) if data["hexes"] else 0
            self.assertEqual((found, len(data["points"] or [])), (cells, points), query)
            self.assertEqual(data["on_map"], points)

    def test_floor_filters(self):
        flat("first", floor=1)
        flat("last", floor=9)
        flat("middle", floor=5)
        self.assertEqual(len(maps.build({"not_first": "1", "mode": "both"})["points"]), 2)
        self.assertEqual(len(maps.build({"not_first": "1", "not_last": "1", "mode": "both"})["points"]), 1)

    def test_district_and_no_address_are_not_on_map(self):
        self.many(3)
        self.many(3, "d", geo_precision="district")
        self.many(3, "n", geo_precision="none", lat=None, lng=None, hex_r7="", hex_r8="", hex_r9="")
        data = maps.build({"mode": "both"})
        self.assertEqual(len(data["points"]), 3)
        self.assertIn("3 объявления", data["hexes"]["features"][0]["properties"]["popup"])
        self.assertEqual(data["on_map"], 3)

    def test_suspect_is_grey_and_left_out_of_cells(self):
        self.many(3)
        flat("suspect", geo_suspect=True)
        flat("outlier", is_outlier=True)
        data = maps.build({"mode": "both", "color": "precision"})
        self.assertIn("3 объявления", data["hexes"]["features"][0]["properties"]["popup"])
        colors = [point[2] for point in data["points"]]
        self.assertEqual(colors.count(maps.SUSPECT), 2)
        self.assertEqual(colors.count(maps.EXACT), 3)
        self.assertEqual({row["label"]: row["count"] for row in data["point_legend"]},
                         {"Точный адрес дома": 3, "Сомнительные координаты или цена": 2})

    def test_street_has_own_color_and_link_leads_to_card(self):
        prop = flat("s", geo_precision="street")
        point = maps.build({"mode": "points", "color": "precision"})["points"][0]
        self.assertEqual(point[2], maps.STREET)
        self.assertEqual(point[4], reverse("listing", args=[prop.pk]))

    def test_modes_show_only_their_layer(self):
        self.many(3)
        self.assertIsNone(maps.build({"mode": "hexes"})["points"])
        self.assertIsNone(maps.build({"mode": "points"})["hexes"])
        both = maps.build({"mode": "both"})
        self.assertTrue(both["hexes"] and both["points"])

    def test_resolution_changes_cells(self):
        self.many(3)
        self.many(3, "b", lat=42.8749, lng=74.6300)
        self.assertEqual(len(maps.build({"res": "9", "mode": "hexes"})["hexes"]["features"]), 2)
        coarse = h3.latlng_to_cell(42.8745, 74.6102, 7) == h3.latlng_to_cell(42.8749, 74.6300, 7)
        self.assertEqual(len(maps.build({"res": "7", "mode": "hexes"})["hexes"]["features"]), 1 if coarse else 2)

    def test_point_limit_is_said_in_words(self):
        self.many(3)
        with mock.patch("realty.maps.MAX_POINTS", 2):
            data = maps.build({"mode": "both"})
        self.assertEqual(len(data["points"]), 2)
        self.assertEqual(data["on_map"], 3)
        self.assertTrue(any("Показаны 2 самых свежих точек из 3" in note for note in data["notes"]))

    def test_value_colors_exist_only_with_estimates(self):
        self.many(3)
        data = maps.build({"color": "value", "mode": "both"})
        self.assertEqual((data["has_estimates"], data["color"]), (False, "price"))
        self.assertNotContains(self.client.get(reverse("map")), "По выгодности")
        flat("cheap", est_diff_pct=-20)
        flat("dear", est_diff_pct=20)
        flat("fair", est_diff_pct=2)
        cache.clear()
        data = maps.build({"color": "value", "mode": "both"})
        self.assertEqual(data["color"], "value")
        colors = [point[2] for point in data["points"]]
        for color in (maps.CHEAP, maps.DEAR, maps.NEAR, maps.NO_ESTIMATE):
            self.assertIn(color, colors)
        self.assertContains(self.client.get(reverse("map")), "По выгодности")

    def test_text_is_escaped_in_tip_and_popup(self):
        bad = '"><img src=x onerror=alert(1)>'
        for i in range(3):
            flat(f"x{i}", address=bad, district=bad)
        data = maps.build({"district": bad, "mode": "both"})
        tip = data["points"][0][3]
        popup = data["hexes"]["features"][0]["properties"]["popup"]
        self.assertNotIn("<img", tip)
        self.assertIn("&lt;img", tip)
        self.assertNotIn("<img", popup)
        self.assertIn("district=", popup)
        page = self.client.get(reverse("map"), {"district": bad}).content.decode()
        self.assertNotIn("<img src=x", page)

    def test_junk_parameters_are_dropped(self):
        self.many(3)
        filters = maps.clean_filters(QueryDict("deal=x&ptype=<b>&rooms=<i>&price_min=abc&price_max=nan&condition=zz"))
        self.assertEqual(filters, {"deal": "sale"})
        response = self.client.get(reverse("map"), {"res": "abc", "mode": "<x>", "view": "<script>", "rooms": "<i>"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["view_value"], views.DEFAULT_VIEW)

    def test_result_is_cached_by_parameters(self):
        self.many(3)
        maps.build({"rooms": "2", "mode": "both"})
        with self.assertNumQueries(0):
            maps.build({"rooms": "2", "mode": "both", "view": "42.8,74.6,13"})  # положение карты в ключ не входит
        with CaptureQueriesContext(connection) as queries:
            maps.build({"rooms": "1", "mode": "both"})
        self.assertGreater(len(queries), 0)
        flat("late")
        self.assertEqual(len(maps.build({"rooms": "2", "mode": "both"})["points"]), 3)  # кэш ещё живёт 5 минут
        maps.invalidate()
        self.assertEqual(len(maps.build({"rooms": "2", "mode": "both"})["points"]), 4)

    def test_scale_legend_for_equal_medians(self):
        self.many(3)
        self.many(3, "b", lat=FAR[0], lng=FAR[1])
        self.assertEqual(maps.build({"mode": "both"})["hex_legend"], [{"color": charts.SEQ[0], "label": num(1000)}])

    def test_district_survives_the_form_and_can_be_removed(self):
        self.many(3, district="Джал")
        response = self.client.get(reverse("map"), {"district": "Джал", "rooms": "2"})
        self.assertContains(response, 'name="district" value="Джал"')
        self.assertEqual(response.context["without_district"], "deal=sale&rooms=2")

    def test_empty_map_says_so(self):
        response = self.client.get(reverse("map"))
        self.assertContains(response, "0 объявлений на продажу")
        self.assertContains(response, "ничего нет")


class ListingsPageTests(SiteCase):
    def rows(self, response):
        return [p.external_id for p in response.context["page"].object_list]

    def test_sorting_by_table_headers(self):
        flat("a", price_usd=50000, area=100, est_diff_pct=-5)
        flat("b", price_usd=70000, area=50, est_diff_pct=10)
        flat("c", price_usd=60000, area=60)
        url = reverse("listings")
        self.assertEqual(self.rows(self.client.get(url, {"sort": "price"})), ["a", "c", "b"])
        self.assertEqual(self.rows(self.client.get(url, {"sort": "-price"})), ["b", "c", "a"])
        self.assertEqual(self.rows(self.client.get(url, {"sort": "ppm2"})), ["a", "c", "b"])
        self.assertEqual(self.rows(self.client.get(url, {"sort": "value"})), ["a", "b", "c"])  # без оценки в конце
        self.assertEqual(self.rows(self.client.get(url, {"sort": "-value"})), ["b", "a", "c"])
        self.assertEqual(self.client.get(url, {"sort": "<bad>"}).context["sort"], "-date")

    def test_sort_buttons_keep_filters(self):
        flat("a")
        response = self.client.get(reverse("listings"), {"sort": "price", "rooms": "2"})
        self.assertEqual([s["value"] for s in response.context["sorts"] if s["on"]], ["price"])
        self.assertContains(response, "rooms=2&amp;sort=-price")

    def test_pagination_by_fifty(self):
        for i in range(51):
            flat(f"k{i}")
        url = reverse("listings")
        self.assertEqual(len(self.rows(self.client.get(url))), 50)
        response = self.client.get(url, {"page": 2})
        self.assertEqual(len(self.rows(response)), 1)
        self.assertContains(response, "Страница 2 из 2")
        self.assertEqual(self.client.get(url, {"page": "x"}).status_code, 200)

    def test_cell_list_matches_popup_count(self):
        for i in range(3):
            flat(f"h{i}")
        flat("outlier", is_outlier=True)
        flat("far", lat=FAR[0], lng=FAR[1])
        cell = geo.hex_cells(42.8745, 74.6102)["hex_r8"]
        response = self.client.get(reverse("listings"), {"hex": cell})
        self.assertEqual(sorted(self.rows(response)), ["h0", "h1", "h2"])
        self.assertContains(response, "Показать все объявления")
        self.assertEqual(len(self.rows(self.client.get(reverse("listings"), {"hex": "bad"}))), 5)

    def test_district_parameter(self):
        flat("a", district="Джал")
        flat("b", district="Центр")
        self.assertEqual(self.rows(self.client.get(reverse("listings"), {"district": "Джал"})), ["a"])

    def test_sale_and_rent_are_separate(self):
        flat("sale")
        flat("rent", deal_type="rent", price_usd=500)
        self.assertEqual(self.rows(self.client.get(reverse("listings"))), ["sale"])
        response = self.client.get(reverse("listings"), {"deal": "rent"})
        self.assertEqual(self.rows(response), ["rent"])
        self.assertContains(response, "/ мес")

    def test_outlier_is_marked_and_no_estimates_said_in_words(self):
        flat("a", is_outlier=True)
        response = self.client.get(reverse("listings"))
        self.assertContains(response, "необычная цена")
        self.assertNotContains(response, "оценки модели</p>")

    def test_csv_only_for_pro(self):
        flat("a")
        response = self.client.get(reverse("listings"), {"format": "csv"})
        self.assertEqual(response["Content-Type"], "text/html; charset=utf-8")
        self.assertNotContains(response, "Скачать CSV")

    def test_csv_keeps_filters_and_opens_in_excel(self):
        self.client = ProClient()
        flat("a", rooms=1, address="=СУММ(A1)", price_usd=65000)
        flat("b", rooms=2, address="Токтогула 5")
        response = self.client.get(reverse("listings"), {"format": "csv", "rooms": "1"})
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"))
        lines = response.content.decode("utf-8-sig").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("Адрес;Район;"))
        self.assertTrue(lines[1].startswith("'=СУММ(A1);"))
        self.assertIn(";65000;", lines[1])
        self.assertNotIn("Токтогула", response.content.decode("utf-8-sig"))

    def test_csv_row_limit(self):
        self.client = ProClient()
        for i in range(3):
            flat(f"k{i}")
        with mock.patch("realty.views.CSV_LIMIT", 2):
            response = self.client.get(reverse("listings"), {"format": "csv"})
        self.assertEqual(len(response.content.decode("utf-8-sig").splitlines()), 3)


class CardTests(SiteCase):
    def card(self, prop, client=None):
        return (client or self.client).get(reverse("listing", args=[prop.pk]))

    def test_unknown_listing_is_404(self):
        self.assertEqual(self.client.get(reverse("listing", args=[999])).status_code, 404)

    def test_all_characteristics_and_original_link(self):
        prop = flat("a", condition="euro", material="brick", series="106", complex_name="Ала-Тоо", builder="Стройка",
                    year_built=2015, floor=4, floors_total=12)
        response = self.card(prop)
        for text in ("Евроремонт", "Кирпич", "106", "Ала-Тоо", "Стройка", "2015", "4 из 12", "Киевская a",
                     "Точный адрес дома", "координаты из карточки", "https://example.org/a"):
            self.assertContains(response, text)

    def test_no_link_without_url_and_unsafe_url_is_not_a_link(self):
        self.assertContains(self.card(flat("a", url="")), "Ссылки на оригинал нет")
        self.assertNotContains(self.card(flat("b", url="javascript:alert(1)")), "javascript:alert")

    def test_estimate_mark_and_caption(self):
        response = self.card(flat("a", est_ppm2=880, est_low=800, est_high=960, est_diff_pct=13.6, est_version="v1"))
        self.assertContains(response, "Дороже рынка на 14%")
        self.assertContains(response, "Это оценка, а не гарантия цены")
        self.assertContains(response, "$" + num(52800))
        self.assertContains(self.card(flat("b", est_ppm2=1200, est_diff_pct=-9.4)), "Дешевле рынка на 9%")
        self.assertContains(self.card(flat("c", est_ppm2=1000, est_diff_pct=0.2)), "На уровне рынка")
        self.assertEqual(self.card(flat("d", est_ppm2=990, est_diff_pct=3)).context["estimate"]["tone"], "")

    def test_missing_estimate_is_said_in_words(self):
        self.assertContains(self.card(flat("a")), "Оценки GeoDom нет")

    def test_district_marked_approximate(self):
        self.assertContains(self.card(flat("a", district_approx=True)), "определён приближённо")
        self.assertNotContains(self.card(flat("b")), "определён приближённо")

    def test_duplicate_links_to_original(self):
        original = flat("orig")
        response = self.card(flat("dup", duplicate_of=original))
        self.assertContains(response, "Это дубликат")
        self.assertContains(response, reverse("listing", args=[original.pk]))
        self.assertNotContains(self.card(original), "Дубликаты этого объявления")  # служебное — только администратору
        staff_client = Client()
        staff_client.force_login(User.objects.create_user("boss", password="x", is_staff=True))
        self.assertContains(self.card(original, staff_client), "Дубликаты этого объявления")

    def test_phones_are_masked_and_text_is_escaped(self):
        text = "Звоните +996 (555) 12-34-56 или 0312 62-12-34, дом 62-12-34. Цена 85 000 <script>alert(1)</script> \U0001F525"
        page = self.card(flat("a", description=text)).content.decode()
        for hidden in ("12-34-56", "62-12-34", "<script>alert", "\U0001F525"):
            self.assertNotIn(hidden, page)
        self.assertIn("[телефон]", page)
        self.assertIn("85 000", page)

    def test_similar_objects(self):
        base = flat("base", area=60)
        lat, lng = h3.cell_to_latlng(next(iter(h3.grid_ring(base.hex_r8, 1))))
        same = flat("same", area=61)
        neighbour = flat("near", lat=lat, lng=lng, area=70)
        flat("rent", deal_type="rent", area=60, price_usd=500)
        flat("house", property_type="house", area=60)
        flat("big", area=100)
        flat("far", lat=FAR[0], lng=FAR[1], area=60)
        flat("dirty", is_outlier=True, area=60)
        self.assertEqual(list(selectors.similar_to(base)), [same, neighbour])
        for i in range(8):
            flat(f"s{i}", area=60)
        self.assertEqual(len(selectors.similar_to(base)), 6)
        self.assertContains(self.card(base), "Похожие рядом")

    def test_price_chart_needs_two_snapshots(self):
        prop = flat("a")
        snapshot(prop, date(2026, 1, 1), 60000)
        response = self.card(prop)
        self.assertNotContains(response, '<figure class="chart"')  # пустой блок истории не показываем
        snapshot(prop, date(2026, 8, 1), 57000)
        response = self.card(prop)
        self.assertContains(response, '<figure class="chart"')
        self.assertContains(response, "Цена снизилась на $" + num(3000))

    def test_short_price_history_chart(self):
        prop = flat("a")
        snapshot(prop, date(2026, 8, 1), 60000)
        snapshot(prop, date(2026, 8, 8), 60000)
        self.assertContains(self.card(prop), "Цена не менялась")

    def test_listing_without_point_has_no_map(self):
        prop = flat("a", geo_precision="district", lat=None, lng=None, hex_r7="", hex_r8="", hex_r9="")
        response = self.card(prop)
        self.assertContains(response, "точки на карте нет")
        self.assertNotContains(response, 'id="card-map"')


class ManualMoveTests(SiteCase):
    NEW = {"lat": "42.8600", "lng": "74.5900"}

    def setUp(self):
        super().setUp()
        self.prop = flat("a", geo_precision="street", geo_suspect=True, geo_distance_m=300)
        self.url = reverse("listing_move", args=[self.prop.pk])

    def login(self, **flags):
        self.client.force_login(User.objects.create_user("worker", **flags))

    def assert_not_moved(self):
        self.prop.refresh_from_db()
        self.assertEqual((self.prop.lat, self.prop.geo_source), (42.8745, "card"))

    def test_anonymous_goes_to_login(self):
        response = self.client.post(self.url, self.NEW)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])
        self.assert_not_moved()

    def test_plain_user_is_refused(self):
        self.login()
        self.assertEqual(self.client.post(self.url, self.NEW).status_code, 403)
        self.assert_not_moved()
        self.assertNotContains(self.client.get(reverse("listing", args=[self.prop.pk])), "Перенести точку")

    def test_get_is_not_allowed(self):
        self.login(is_staff=True)
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_csrf_is_required(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(User.objects.create_user("strict", is_staff=True))
        self.assertEqual(client.post(self.url, self.NEW).status_code, 403)
        self.assert_not_moved()

    def test_staff_moves_point(self):
        self.login(is_staff=True)
        self.assertContains(self.client.get(reverse("listing", args=[self.prop.pk])), "Перенести точку")
        maps.build({"mode": "both"})
        self.client.post(self.url, self.NEW)
        self.prop.refresh_from_db()
        self.assertEqual((self.prop.lat, self.prop.lng, self.prop.geo_precision, self.prop.geo_source),
                         (42.86, 74.59, "exact", "manual"))
        self.assertEqual(self.prop.hex_r8, geo.hex_cells(42.86, 74.59)["hex_r8"])
        self.assertFalse(self.prop.geo_suspect)
        self.assertIsNone(self.prop.geo_distance_m)
        self.assertEqual(maps.build({"mode": "both"})["points"][0][0], 42.86)  # кэш карты сброшен

    def test_point_outside_city_is_refused(self):
        self.login(is_staff=True)
        response = self.client.post(self.url, {"lat": "10", "lng": "20"}, follow=True)
        self.assertContains(response, "вне города")
        self.assert_not_moved()
        self.client.post(self.url, {"lat": "abc", "lng": ""})
        self.assert_not_moved()

    def test_comma_is_accepted_as_decimal_mark(self):
        self.login(is_staff=True)
        self.client.post(self.url, {"lat": "42,86", "lng": "74,59"})
        self.prop.refresh_from_db()
        self.assertEqual(self.prop.lat, 42.86)


class FavoritesTests(SiteCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("buyer")
        self.prop = flat("a")

    def test_anonymous_goes_to_login_and_is_offered_signup(self):
        self.assertEqual(self.client.get(reverse("favorites")).status_code, 302)
        self.assertEqual(self.client.post(reverse("favorite_toggle", args=[self.prop.pk])).status_code, 302)
        self.assertFalse(Favorite.objects.exists())
        card = self.client.get(reverse("listing", args=[self.prop.pk]))
        self.assertContains(card, "why=favorite")  # кнопка ведёт к регистрации, а не сохраняет
        self.assertNotContains(card, reverse("favorite_toggle", args=[self.prop.pk]))

    def test_toggle(self):
        self.client.force_login(self.user)
        card = reverse("listing", args=[self.prop.pk])
        self.assertContains(self.client.get(card), "В избранное")
        self.client.post(reverse("favorite_toggle", args=[self.prop.pk]))
        self.assertContains(self.client.get(card), "Убрать из избранного")
        self.assertContains(self.client.get(reverse("favorites")), "Киевская a")
        self.client.post(reverse("favorite_toggle", args=[self.prop.pk]))
        self.assertFalse(Favorite.objects.exists())

    def test_save_search_keeps_only_known_filters(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("search_save"), {"query": "deal=rent&rooms=2&price_max=500&evil=1",
                                                             "next": "/listings/?deal=rent"})
        self.assertEqual(response["Location"], "/listings/?deal=rent")
        saved = SavedSearch.objects.get()
        self.assertIn("rooms=2", saved.query)
        self.assertIn("price_max=500", saved.query)
        self.assertNotIn("evil", saved.query)
        self.assertIn("Аренда", saved.name)
        self.assertContains(self.client.get(reverse("favorites")), "Аренда")

    def test_save_search_does_not_redirect_outside(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("search_save"), {"query": "", "next": "https://example.org/"})
        self.assertEqual(response["Location"], reverse("favorites"))

    def test_foreign_search_cannot_be_deleted(self):
        other = User.objects.create_user("other")
        saved = SavedSearch.objects.create(user=other, name="чужой", query="deal=sale")
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(reverse("search_delete", args=[saved.pk])).status_code, 404)
        self.client.force_login(other)
        self.client.post(reverse("search_delete", args=[saved.pk]))
        self.assertFalse(SavedSearch.objects.exists())

    def test_form_is_shown_only_when_logged_in(self):
        self.assertNotContains(self.client.get(reverse("map")), "Сохранить поиск")
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("map")), "Сохранить поиск")
        self.assertContains(self.client.get(reverse("listings")), "Сохранить поиск")


class RealtyApiTests(SiteCase):
    def get(self, path, **params):
        return self.client.get(f"/api/{path}", params)

    def assert_error(self, response, code, status=400):
        self.assertEqual(response.status_code, status)
        body = response.json()
        self.assertEqual(body["code"], code)
        self.assertTrue(body["message"])

    def test_properties_filters_and_fields(self):
        flat("a", rooms=1, est_ppm2=900, est_diff_pct=5)
        flat("b", rooms=2)
        flat("r", deal_type="rent", price_usd=500)
        body = self.get("properties/").json()
        self.assertEqual(len(body["results"]), 2)
        self.assertEqual(body["limit"], 1000)
        self.assertIsNone(body["next_cursor"])
        row = self.get("properties/", rooms="1").json()["results"][0]
        for field in ("lat", "lng", "geo_precision", "price_usd", "price_per_m2", "est_ppm2", "est_diff_pct"):
            self.assertIn(field, row)
        self.assertEqual(row["est_ppm2"], 900)
        self.assertEqual(len(self.get("properties/", deal="rent").json()["results"]), 1)
        self.assertEqual(len(self.get("properties/", bbox="42.87,74.60,42.88,74.62").json()["results"]), 2)
        self.assertEqual(len(self.get("properties/", bbox="10,10,11,11").json()["results"]), 0)

    def test_properties_cursor_walks_all_rows(self):
        expected = [flat(f"k{i}").pk for i in range(5)]
        seen, cursor = [], ""
        for _ in range(4):
            body = self.get("properties/", limit=2, cursor=cursor).json()
            seen += [row["id"] for row in body["results"]]
            cursor = body["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(seen, expected)

    def test_properties_limit_has_maximum(self):
        self.assertEqual(self.get("properties/", limit=99999).json()["limit"], 5000)

    def test_properties_min_precision_and_hidden_coordinates(self):
        flat("exact")
        flat("street", geo_precision="street")
        flat("area", geo_precision="district")
        rows = self.get("properties/").json()["results"]
        self.assertEqual(len(rows), 3)
        area = next(row for row in rows if row["geo_precision"] == "district")
        self.assertIsNone(area["lat"])
        self.assertEqual(len(self.get("properties/", min_precision="exact").json()["results"]), 1)
        self.assertEqual(len(self.get("properties/", min_precision="street").json()["results"]), 2)

    def test_errors_have_code_and_message(self):
        self.assert_error(self.get("properties/", limit="x"), "bad_limit")
        self.assert_error(self.get("properties/", limit=0), "bad_limit")
        self.assert_error(self.get("properties/", cursor="x"), "bad_cursor")
        self.assert_error(self.get("properties/", deal="x"), "bad_deal")
        self.assert_error(self.get("properties/", price_min="x"), "bad_number")
        self.assert_error(self.get("properties/", bbox="1,2"), "bad_bbox")
        self.assert_error(self.get("properties/999/"), "not_found", 404)
        self.assert_error(self.get("analytics/hex/", res=6), "bad_res")
        self.assert_error(self.get("analytics/hex/", res="x"), "bad_res")
        self.assert_error(self.get("analytics/hex/", min_count="x"), "bad_min_count")
        self.assert_error(self.get("analytics/hex/not-a-cell/"), "bad_hex")
        self.assert_error(self.client.post("/api/properties/"), "method_not_allowed", 405)

    def test_card_has_history_similar_and_no_phones(self):
        prop = flat("a", description="Звоните 0555 123 456")
        other = flat("b")
        snapshot(prop, date(2026, 1, 1), 60000)
        body = self.get(f"properties/{prop.pk}/").json()
        self.assertEqual(body["price_history"], [{"date": "2026-01-01", "price_usd": 60000.0}])
        self.assertEqual([row["id"] for row in body["similar"]], [other.pk])
        self.assertNotIn("0555", body["description"])
        self.assertNotIn("phone_hash", body)
        self.assertEqual(body["estimate_note"], "оценка модели, не гарантия цены")

    def test_hex_geojson(self):
        for i, price in enumerate([50000, 60000, 70000, 80000, 90000]):
            flat(f"p{i}", price_usd=price, area=50)
        flat("a", lat=FAR[0], lng=FAR[1])
        flat("b", lat=FAR[0], lng=FAR[1])
        body = self.get("analytics/hex/", res=8).json()
        self.assertEqual(body["type"], "FeatureCollection")
        self.assertEqual(len(body["features"]), 1)
        feature = body["features"][0]
        self.assertEqual(feature["geometry"]["type"], "Polygon")
        self.assertEqual(feature["properties"]["count"], 5)
        self.assertEqual(feature["properties"]["median_ppm2"], 1400)
        self.assertEqual((feature["properties"]["p25"], feature["properties"]["p75"]), (1200, 1600))
        self.assertEqual(feature["properties"]["mean_area"], 50)
        self.assertFalse(feature["properties"]["few"])
        self.assertEqual(self.get("analytics/hex/", res=8, min_count=6).json()["features"], [])
        self.assertEqual(self.get("analytics/hex/", res=8, min_count=1).json()["min_count"], 3)
        self.assertEqual(self.get("analytics/hex/", res=8, rooms="4").json()["features"], [])

    def test_hex_response_is_cached(self):
        for i in range(3):
            flat(f"k{i}")
        self.get("analytics/hex/", res=8)
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.get("analytics/hex/", res=8).status_code, 200)
        self.assertEqual(len(queries), 0)

    def test_hex_card(self):
        for i in range(5):
            flat(f"k{i}")
        flat("rent", deal_type="rent", price_usd=500)
        cell = geo.hex_cells(42.8745, 74.6102)["hex_r8"]
        FactMonthlyPrice.objects.create(scope="hex", key=cell, deal_type="sale", property_type="all",
                                        month=date(2026, 10, 1), count=7, median_ppm2=1000, p25=900, p75=1100,
                                        basis="published")
        body = self.get(f"analytics/hex/{cell}/").json()
        self.assertEqual(body["metrics"]["count"], 5)
        self.assertEqual(len(body["listings"]), 5)
        self.assertEqual(body["monthly"][0]["month"], "2026-10-01")
        self.assertTrue(body["monthly"][0]["preliminary"])
        self.assertEqual(self.get(f"analytics/hex/{cell}/", deal="rent").json()["metrics"]["count"], 1)
        empty = next(iter(h3.grid_ring(cell, 3)))
        self.assertEqual(self.get(f"analytics/hex/{empty}/").json()["metrics"]["count"], 0)


class StaffDataEntryTests(NoNetworkCase):
    """Ручной ввод: та же проверка адреса и те же слои, что у сбора с сайтов. Фоновый поток в тестах идёт сразу."""

    FORM = {"deal": "sale", "ptype": "apartment", "street": "Киевская", "house": "95", "price": "85000", "currency": "USD",
            "area": "64", "rooms": "2", "floor": "5", "floors_total": "9", "condition": "euro", "material": "brick",
            "lat": str(POINT[0]), "lng": str(POINT[1])}

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user("boss", password="x", is_staff=True)
        self.client.force_login(self.admin)
        spawn = mock.patch("realty.jobs._spawn", side_effect=lambda fn: fn())
        spawn.start()
        self.addCleanup(spawn.stop)
        connections = mock.patch("realty.jobs.connections")
        connections.start()
        self.addCleanup(connections.stop)

    def test_pages_are_only_for_staff(self):
        names = ["staff", "staff_add", "staff_rejected", "staff_import", "staff_series", "staff_template"]
        for name in names:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.client.logout()
        for name in names:
            self.assertEqual(self.client.get(reverse(name)).status_code, 302, name)
        self.client.force_login(User.objects.create_user("guest", password="x"))
        self.assertEqual(self.client.get(reverse("staff")).status_code, 302)

    def test_form_adds_listing_through_all_layers(self):
        response = self.client.post(reverse("staff_add"), self.FORM)
        self.assertRedirects(response, reverse("staff_add"))
        prop = Property.objects.get(source="manual")
        self.assertEqual((prop.street, prop.house_number, prop.geo_precision), ("Киевская", "95", "exact"))
        self.assertEqual(prop.price_per_m2, round(85000 / 64, 2))
        self.assertTrue(prop.is_active)
        self.assertEqual(len(lake.read_bronze("manual", timezone.localdate())), 1)
        self.assertEqual(PipelineRun.objects.get(dag="manual_refresh").status, "success")
        self.assertEqual(int(FactListingSnapshot.objects.filter(listing_id=prop.pk).count()), 1)

    def test_form_without_house_number_is_refused_with_reason(self):
        response = self.client.post(reverse("staff_add"), {**self.FORM, "street": "Вефа", "house": "нет"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "не принято")
        self.assertFalse(Property.objects.filter(source="manual").exists())

    def test_new_snapshot_keeps_earlier_listings_but_they_are_not_counted_as_viewed(self):
        self.bronze([house_payload(1)])
        cleaning.clean_day(DAY, network=False)
        self.client.post(reverse("staff_add"), self.FORM)
        today = lake.read_silver(timezone.localdate())
        self.assertEqual(len(today), 2)
        self.assertEqual(sorted(today["carried"].tolist()), [False, True])
        self.assertEqual(warehouse_quality.compute(timezone.localdate())["accepted"], 1)

    def test_manual_listing_is_not_deactivated_by_later_days(self):
        self.client.post(reverse("staff_add"), self.FORM)
        Property.objects.update(last_seen_at=cleaning.noon(DAY) - timedelta(days=30))
        self.client.post(reverse("staff_add"), {**self.FORM, "house": "97"})
        self.assertEqual(Property.objects.filter(source="manual", is_active=True).count(), 2)

    def test_fixing_address_brings_rejected_listing_to_map(self):
        payload = house_payload(5)
        payload["address"], payload["house_number"] = "Киевская", ""
        self.bronze([payload])
        cleaning.clean_day(DAY, network=False)
        row = RejectedListing.objects.get(external_id="5")
        self.assertEqual(row.reason, "no_house_number")
        self.assertEqual(self.client.get(reverse("staff_rejected")).status_code, 200)
        self.assertEqual(self.client.get(reverse("staff_fix", args=[row.pk])).status_code, 200)
        response = self.client.post(reverse("staff_fix", args=[row.pk]),
                                    {"street": "Киевская", "house": "12", "lat": POINT[0], "lng": POINT[1]})
        self.assertRedirects(response, reverse("staff_rejected"))
        prop = Property.objects.get(external_id="5")
        self.assertEqual((prop.house_number, prop.is_active), ("12", True))
        self.assertFalse(RejectedListing.objects.filter(external_id="5", seen_on=DAY).exists())
        # Повторная полная очистка дня правку не теряет.
        cleaning.clean_day(DAY, network=False)
        self.assertEqual(Property.objects.get(external_id="5").house_number, "12")

    def test_fix_without_real_house_stays_rejected(self):
        payload = house_payload(5)
        payload["address"], payload["house_number"], payload["lat"], payload["lng"] = "Киевская", "", None, None
        self.bronze([payload])
        cleaning.clean_day(DAY, network=False)
        row = RejectedListing.objects.get(external_id="5")
        response = self.client.post(reverse("staff_fix", args=[row.pk]), {"street": "Вефа", "house": "нет"})
        self.assertContains(response, "Пока не принято")
        self.assertFalse(Property.objects.filter(external_id="5").exists())

    def test_table_import_counts_accepted_and_rejected(self):
        header = "сделка;тип;улица;дом;цена;площадь;широта;долгота;дата"
        good = f"продажа;квартира;Киевская;95;85000;64;{POINT[0]};{POINT[1]};20.10.2026"
        no_house = f"аренда;квартира;Киевская;;400;40;{POINT[0]};{POINT[1]};"
        broken = "продажа;квартира;Киевская;9;;64;;;"
        rows, errors = staff.parse_table("\n".join([header, good, no_house, broken]).encode("cp1251"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(errors), 1)
        staff._import_rows(rows, errors, timezone.localdate())
        self.assertEqual(Property.objects.filter(source="manual").count(), 1)
        self.assertEqual(Property.objects.get(source="manual").published_at.date().isoformat(), "2026-10-20")
        self.assertEqual(RejectedListing.objects.get(source="manual").reason, "no_house_number")
        self.assertIn("Принято 1 из 3", staff.last_import().message)

    def test_table_without_required_columns_is_explained(self):
        rows, errors = staff.parse_table("улица;дом\nКиевская;9".encode())
        self.assertEqual(rows, [])
        self.assertIn("сделка", errors[0])

    def test_template_can_be_read_back(self):
        rows, errors = staff.parse_table(self.client.get(reverse("staff_template")).content)
        self.assertEqual((len(rows), errors), (1, []))
        self.assertEqual((rows[0]["deal"], rows[0]["ptype"], rows[0]["street"]), ("sale", "apartment", "Киевская"))


class StreetLevelTests(NoNetworkCase):
    """Только улица: принимается, если точка продавца лежит у этой улицы (решение владельца, раздел 8 ТЗ)."""

    # Отрезок улицы вдоль широты через POINT: точка объявления лежит прямо на нём.
    WAYS = [{"tags": {"name": "Киев көчөсү", "name:ru": "Киевская улица"},
             "geometry": [{"lat": POINT[0], "lon": POINT[1] - 0.01}, {"lat": POINT[0], "lon": POINT[1] + 0.01}]},
            {"tags": {"name": "Калык Акиев көчөсү"},
             "geometry": [{"lat": POINT[0] + 0.05, "lon": POINT[1]}, {"lat": POINT[0] + 0.05, "lon": POINT[1] + 0.01}]}]

    def setUp(self):
        super().setUp()
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        override = override_settings(DATA_DIR=Path(folder))
        override.enable()
        self.addCleanup(override.disable)
        streets.save(self.WAYS)
        self.addCleanup(streets.reset)

    def street_only(self, **changes):
        return validator.validate(raw_listing(address_raw="ул. Киевская", house_number_raw="", **changes), day=DAY)

    def test_names_match_across_languages_and_endings(self):
        self.assertEqual(streets.tokens("Аалы Токомбаев проспекти") & streets.tokens("Токомбаева"), {"токомба"})
        self.assertEqual(streets.tokens("Киевская улица"), streets.tokens("Киев көчөсү"))
        self.assertLess(streets.distance_m(POINT[0], POINT[1], "Киевская"), 1)
        self.assertGreater(streets.distance_m(POINT[0], POINT[1], "Акиева"), 5000)  # не путается с Киевской
        self.assertIsNone(streets.distance_m(POINT[0], POINT[1], "Несуществующая"))

    def test_point_at_the_street_is_accepted_as_street_precision(self):
        decision = self.street_only(lat=POINT[0] + 0.001)  # около 110 м от улицы
        self.assertEqual(decision.status, "accepted")
        self.assertEqual(decision.fields["geo_precision"], "street")
        self.assertEqual((decision.fields["address"], decision.fields["house_number"]), ("Киевская", ""))
        self.assertAlmostEqual(decision.fields["geo_distance_m"], 110, delta=5)
        self.assertTrue(decision.fields["hex_r8"])

    def test_far_point_missing_point_and_unknown_street_are_refused(self):
        far = self.street_only(lat=POINT[0] + 0.01)
        self.assertEqual((far.status, far.reason), ("rejected", "geo_mismatch"))
        nowhere = self.street_only(lat=None, lng=None)
        self.assertEqual((nowhere.status, nowhere.reason), ("rejected", "no_house_number"))
        unknown = validator.validate(raw_listing(address_raw="ул. Несуществующая", house_number_raw=""), day=DAY)
        self.assertEqual(unknown.reason, "no_house_number")
        self.assertIn("OpenStreetMap", unknown.detail)

    def test_area_names_and_switched_off_rule_stay_refused(self):
        area = validator.validate(raw_listing(address_raw="мкр Джал", house_number_raw=""), day=DAY)
        self.assertEqual(area.status, "rejected")
        with override_settings(ACCEPT_STREET_LEVEL=False):
            self.assertEqual(self.street_only().reason, "no_house_number")

    def test_house_number_still_wins(self):
        self.assertEqual(validator.validate(raw_listing(), day=DAY).fields["geo_precision"], "exact")

    def test_street_from_text(self):
        cases = {"3 комнаты, ул. Киевская / Уметалиева, 2 этаж": "ул. Киевская", "на пр. Чуй возле ЦУМа": "пр. Чуй",
                 "Адрес: ул.Тенир тоо": "ул. Тенир тоо", "в микрорайоне Джал": "", "рядом с Вефой": ""}
        for text, street in cases.items():
            self.assertEqual(normalize.street_from_text(text), street, text)

    def test_lalafo_street_from_description_reaches_the_map(self):
        payload = lalafo_payload(7, description="Продаю квартиру на ул. Киевская, 3 этаж", lat=POINT[0], lng=POINT[1])
        raw = lalafo.parse(payload)
        self.assertEqual(raw.address_raw, "ул. Киевская")
        self.assertEqual(validator.validate(raw, day=DAY).fields["geo_precision"], "street")


class AccessTests(SiteCase):
    """Посетитель видит простые разделы, Pro — аналитику, администратор — служебные страницы."""

    def test_guest_sees_pro_offer_instead_of_market(self):
        response = self.client.get(reverse("market"))
        self.assertContains(response, "Этот раздел входит в GeoDom Pro")
        self.assertNotContains(response, "Обзор рынка")
        self.assertIn(reverse("login"), self.client.get(reverse("quality"))["Location"])

    def test_request_and_grant_pro(self):
        user = User.objects.create_user("builder", password="x")
        self.client.force_login(user)
        self.client.post(reverse("pro"))
        self.assertContains(self.client.get(reverse("pro")), "Заявка отправлена")
        staff_user = User.objects.create_user("boss", password="x", is_staff=True)
        admin = Client()
        admin.force_login(staff_user)
        self.assertContains(admin.get(reverse("staff")), "builder")
        admin.post(reverse("staff_pro_grant", args=[user.pk]))
        response = self.client.get(reverse("market"))
        self.assertNotContains(response, "Этот раздел входит в GeoDom Pro")
        self.assertContains(self.client.get(reverse("map")), "Рынок подробно")

    def test_prices_page_ranks_districts_and_links_to_listings(self):
        for i in range(5):
            flat(f"cheap{i}", district="Джал", price_usd=50000 + i)
            flat(f"dear{i}", district="Центр", price_usd=150000 + i)
        response = self.client.get(reverse("prices"))
        names = [r["name"] for r in response.context["rows"]]
        self.assertEqual(names, ["Джал", "Центр"])
        self.assertContains(response, "district=%D0%94%D0%B6%D0%B0%D0%BB")

    def test_pro_sees_only_business_reports(self):
        pro = ProClient()
        self.assertEqual([x[0] for x in pro.get(reverse("reports")).context["reports"]], ["market", "limits"])
        self.assertEqual(pro.get(reverse("report", args=["models"])).status_code, 404)

    def test_guest_favorite_leads_to_signup(self):
        flat("a")
        response = self.client.get(reverse("listings"))
        self.assertContains(response, "why=favorite")


class MarketBlockTests(SiteCase):
    """Цена против рынка, ипотека, сомы и сравнение до 5 объявлений на странице объявления."""

    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()

    def test_position_against_similar_and_model(self):
        from realty import market
        for i, price in enumerate([54000, 57000, 60000, 63000, 66000, 69000, 72000, 75000, 78000]):
            flat(f"s{i}", price_usd=price)
        prop = flat("x", price_usd=48000, est_ppm2=1000, est_low=900, est_high=1100)
        pos = market.market_position(prop)
        self.assertEqual(pos["count"], 9)
        self.assertEqual(pos["median"], 1100)
        self.assertEqual(pos["vs_median"], -27)
        self.assertEqual(pos["pos"]["median"], 50.0)
        self.assertLess(pos["pos"]["price"], pos["pos"]["model"])
        self.assertTrue(pos["agree"])
        self.assertEqual(pos["accuracy"], "medium")
        response = self.client.get(reverse("listing", args=[prop.pk]))
        self.assertContains(response, "Цена против рынка")
        self.assertContains(response, "27% дешевле")
        self.assertContains(response, "Точность: средняя")

    def test_disagreement_lowers_accuracy(self):
        from realty import market
        for i in range(14):
            flat(f"s{i}", price_usd=60000 + i * 300)
        prop = flat("x", est_ppm2=1400, est_low=1300, est_high=1500)
        pos = market.market_position(prop)
        self.assertFalse(pos["agree"])
        self.assertEqual(pos["accuracy"], "medium")
        self.assertIn("расходятся", pos["reasons"][-1])

    def test_few_similar_means_low_accuracy(self):
        from realty import market
        prop = flat("x", est_ppm2=1000, est_low=500, est_high=1500)
        pos = market.market_position(prop)
        self.assertEqual((pos["count"], pos["accuracy"], pos["median"]), (0, "low", None))

    def test_mortgage_payment_formula(self):
        from realty import market
        self.assertAlmostEqual(market.monthly_payment(1_000_000, 12, 10), 14347.09, places=1)
        self.assertAlmostEqual(market.monthly_payment(120_000, 0, 10), 1000)
        prop = flat("x")
        response = self.client.get(reverse("listing", args=[prop.pk]))
        self.assertContains(response, "Ипотечный калькулятор")
        self.assertContains(response, "Ипотека от")
        rent = flat("r", deal_type="rent", price_usd=500)
        self.assertNotContains(self.client.get(reverse("listing", args=[rent.pk])), "Ипотечный калькулятор")

    def test_price_in_som(self):
        from realty.templatetags.geodom import kgs
        with mock.patch("realty.market.usd_rate", return_value=(87.5, None)):
            self.assertEqual(kgs(67500), num(5906000) + " сом")
            self.assertEqual(kgs(500), num(43750) + " сом")

    def test_compare_up_to_five_without_login(self):
        props = [flat(f"c{i}", price_usd=60000 + i * 1000, est_ppm2=1000, est_diff_pct=i * 2 - 4) for i in range(6)]
        for prop in props[:5]:
            self.client.post(reverse("compare_toggle", args=[prop.pk]), {"next": reverse("listings")})
        response = self.client.post(reverse("compare_toggle", args=[props[5].pk]), follow=True)
        self.assertContains(response, "не больше 5")
        page = self.client.get(reverse("listing_compare"))
        self.assertEqual([p.pk for p in page.context["props"]], [p.pk for p in props[:5]])
        self.assertContains(page, "Цена против оценки")
        self.assertContains(page, "лучше")
        self.assertContains(page, "Сравнение <b>5</b>")
        self.client.post(reverse("compare_toggle", args=[props[0].pk]))
        self.assertEqual(len(self.client.get(reverse("listing_compare")).context["props"]), 4)

    def test_guest_with_compare_list_is_not_served_cached_page(self):
        prop = flat("x")
        with self.settings(PAGE_CACHE_SECONDS=60):
            self.client.get(reverse("listing", args=[prop.pk]))  # чистая копия в кэше
            self.client.post(reverse("compare_toggle", args=[prop.pk]))
            self.assertContains(self.client.get(reverse("listing", args=[prop.pk])), "В сравнении")

    def test_headline_and_breadcrumbs(self):
        prop = flat("x", rooms=2, area=56.3, floor=5, floors_total=18)
        response = self.client.get(reverse("listing", args=[prop.pk]))
        self.assertContains(response, "2-комн. квартира, 56,3 м², 5/18 этаж")
        self.assertContains(response, "district=%D0%A6%D0%B5%D0%BD%D1%82%D1%80")
