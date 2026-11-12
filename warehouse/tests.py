import json
import os
import tempfile
from datetime import date, datetime, timedelta, timezone as tz
from io import StringIO
from pathlib import Path
from unittest import mock, skipUnless

import numpy as np
import pandas as pd
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

import run as run_script
from config.testing import ProClient, StaffClient
from pricing.models import ModelVersion
from realty import normalize
from realty.models import District, Property, RejectedListing, ReviewItem

from . import dashboards as dash
from . import engine, external, lake, marts, quality
from .models import (DimDate, DimLocation, DimMaterial, DimProperty, DimSource, FactChatEvent, FactDistrictPriceDaily,
                     FactForecast, FactHexPriceDaily, FactListingSnapshot, FactMacro, FactMaterialPrice, FactMonthlyPrice,
                     PipelineRun, QualityDaily)

DAY = date(2026, 3, 15)
HEX7, HEX8, HEX9 = "871f1b0a2ffffff", "881f1b0a2bfffff", "891f1b0a2bbffff"


def row(property_id, ppm2=1000.0, area=50.0, **extra):
    """Строка silver с разумными значениями; менять в тесте нужно только то, что важно для него."""
    base = {"property_id": property_id, "source": "house", "external_id": str(property_id), "city": "Бишкек",
            "deal_type": "sale", "property_type": "apartment", "rooms": 2, "floor": 3, "floors_total": 9,
            "condition": "good", "material": "brick", "builder": "", "complex_name": "", "price_usd": ppm2 * area,
            "area": area, "price_per_m2": ppm2, "district": "Джал", "lat": 42.84, "lng": 74.58,
            "geo_precision": "exact", "hex_r7": HEX7, "hex_r8": HEX8, "hex_r9": HEX9, "is_outlier": False,
            "geo_suspect": False, "duplicate_of_id": None, "published_at": "2026-03-01T10:00:00+06:00",
            "first_seen_at": "2026-03-02T10:00:00+06:00"}
    return {**base, **extra}


def listing(pk, published=None, est=None):
    return Property.objects.create(id=pk, source="house", external_id=str(pk), deal_type="sale", price_usd=50000,
                                   area=50, price_per_m2=1000, published_at=published, est_diff_pct=est)


class LakeCase(TestCase):
    """База в памяти и своё озеро во временной папке: чужие данные тесты не трогают."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        override = override_settings(LAKE_ROOT=folder.name, DATA_DIR=Path(folder.name))
        override.enable()
        self.addCleanup(override.disable)

    def silver(self, day, *rows):
        lake.write_silver(day, pd.DataFrame(rows))


class GroupApplyTest(SimpleTestCase):
    frame = pd.DataFrame({"a": ["x", "x", "y"], "b": ["p", "p", "q"], "price_per_m2": [100.0, 300.0, 50.0],
                          "area": [10.0, 30.0, 5.0], "price_usd": [1000.0, 9000.0, 250.0]})
    schema = "a string, b string, count long, median_ppm2 double, p25 double, p75 double"

    def test_pandas_groups(self):
        out = engine.group_apply(self.frame, ["a", "b"], engine.monthly_stats, self.schema, "pandas")
        self.assertEqual(list(out.columns), ["a", "b", "count", "median_ppm2", "p25", "p75"])
        self.assertEqual(out.to_dict("records"), [
            {"a": "x", "b": "p", "count": 2, "median_ppm2": 200.0, "p25": 150.0, "p75": 250.0},
            {"a": "y", "b": "q", "count": 1, "median_ppm2": 50.0, "p25": 50.0, "p75": 50.0}])

    def test_empty_table_keeps_columns(self):
        out = engine.group_apply(self.frame.iloc[0:0], ["a", "b"], engine.monthly_stats, self.schema, "pandas")
        self.assertTrue(out.empty)
        self.assertEqual(list(out.columns), ["a", "b", "count", "median_ppm2", "p25", "p75"])

    def test_engine_comes_from_settings(self):
        with override_settings(ETL_ENGINE="flink"), self.assertRaisesMessage(ValueError, "flink"):
            engine.group_apply(self.frame, ["a"], engine.monthly_stats, self.schema)

    @skipUnless(os.environ.get("GEODOM_TEST_SPARK"), "Spark проверяется по запросу: GEODOM_TEST_SPARK=1")
    def test_spark_gives_same_table_as_pandas(self):
        schema = "a string, b string, " + marts.HEX_SCHEMA.split("rooms_group string, ")[1]
        spark = engine.group_apply(self.frame, ["a", "b"], engine.price_stats, schema, "spark")
        pandas = engine.group_apply(self.frame, ["a", "b"], engine.price_stats, schema, "pandas")
        pd.testing.assert_frame_equal(spark, pandas, check_dtype=False)


class BuildDayTest(LakeCase):
    def stats(self, deal="sale", ptype="apartment", rooms="2", district="Джал"):
        return FactDistrictPriceDaily.objects.get(date_id=marts.date_key(DAY), district=district, deal_type=deal,
                                                  property_type=ptype, rooms_group=rooms)

    def test_rebuild_does_not_change_row_counts(self):
        self.silver(DAY, row(1), row(2, ppm2=1500.0, rooms=3), row(3, builder="Элитстрой", duplicate_of_id=1))
        tables = [DimDate, DimLocation, DimProperty, DimSource, FactListingSnapshot, FactHexPriceDaily,
                  FactDistrictPriceDaily]
        first = marts.build_day(DAY)
        counts = [t.objects.count() for t in tables]
        self.assertEqual(first["snapshots"], 3)
        self.assertEqual(marts.build_day(DAY), first)
        self.assertEqual([t.objects.count() for t in tables], counts)

    def test_rebuild_replaces_old_values(self):
        self.silver(DAY, row(1))
        marts.build_day(DAY)
        self.silver(DAY, row(1, ppm2=2000.0))
        marts.build_day(DAY)
        self.assertEqual(self.stats().median_ppm2, 2000.0)

    def test_median_and_quartiles_on_known_numbers(self):
        self.silver(DAY, *[row(i, ppm2=p, area=a) for i, (p, a) in
                           enumerate([(100.0, 10.0), (200.0, 20.0), (300.0, 30.0), (400.0, 40.0), (900.0, 50.0)], 1)])
        marts.build_day(DAY)
        s = self.stats()
        self.assertEqual((s.count, s.median_ppm2, s.p25, s.p75, s.mean_ppm2), (5, 300.0, 200.0, 400.0, 380.0))
        self.assertEqual((s.median_area, s.median_price), (30.0, 9000.0))
        cell = FactHexPriceDaily.objects.get(hex_id=HEX8, resolution=8, deal_type="sale", property_type="apartment",
                                             rooms_group="2")
        self.assertEqual((cell.count, cell.median_ppm2, cell.p25, cell.p75), (5, 300.0, 200.0, 400.0))

    def test_every_resolution_and_all_groups(self):
        self.silver(DAY, row(1), row(2, rooms=None), row(3, rooms=5), row(4, property_type="house", rooms=1))
        marts.build_day(DAY)
        for res, cell in ((7, HEX7), (8, HEX8), (9, HEX9)):
            self.assertEqual(FactHexPriceDaily.objects.get(hex_id=cell, resolution=res, deal_type="sale",
                                                           property_type="all", rooms_group="all").count, 4)
        self.assertEqual(self.stats(ptype="all", rooms="all").count, 4)
        self.assertEqual(self.stats(rooms="-").count, 1)
        self.assertEqual(self.stats(rooms="4+").count, 1)
        self.assertEqual(self.stats(ptype="house", rooms="1").count, 1)

    def test_duplicates_outliers_and_suspect_points_stay_out_of_aggregates(self):
        self.silver(DAY, row(1, ppm2=1000.0), row(2, ppm2=9000.0, duplicate_of_id=1), row(3, ppm2=9000.0, is_outlier=True),
                    row(4, ppm2=9000.0, geo_suspect=True))
        marts.build_day(DAY)
        self.assertEqual((self.stats().count, self.stats().median_ppm2), (1, 1000.0))
        snapshots = FactListingSnapshot.objects.order_by("listing_id")
        self.assertEqual([s.is_clean for s in snapshots], [True, False, False, False])

    def test_sale_and_rent_are_separate(self):
        self.silver(DAY, row(1, ppm2=1000.0), row(2, ppm2=8.0, deal_type="rent"))
        marts.build_day(DAY)
        self.assertEqual(self.stats("sale", "all", "all").median_ppm2, 1000.0)
        self.assertEqual(self.stats("rent", "all", "all").median_ppm2, 8.0)
        self.assertEqual(self.stats("sale", "all", "all", "Бишкек").count, 1)
        self.assertFalse(FactDistrictPriceDaily.objects.exclude(deal_type__in=["sale", "rent"]).exists())

    def test_city_row_includes_listings_without_district(self):
        self.silver(DAY, row(1), row(2, district=""), row(3, district=None))
        marts.build_day(DAY)
        self.assertEqual(self.stats(rooms="all", ptype="all", district="Бишкек").count, 3)
        self.assertEqual(self.stats(rooms="all", ptype="all").count, 1)

    def test_days_on_market_from_published_else_first_seen(self):
        self.silver(DAY,
                    row(1, published_at="2026-03-05T12:00:00+06:00"),
                    row(2, published_at=None, first_seen_at="2026-03-10T12:00:00+06:00"),
                    # 20:00 UTC 14 марта в Бишкеке уже 15 марта: день считается по местному времени.
                    row(3, published_at="2026-03-14T20:00:00+00:00"),
                    row(4, published_at="2026-03-20T12:00:00+06:00"),
                    row(5, published_at=None, first_seen_at=None))
        marts.build_day(DAY)
        days = dict(FactListingSnapshot.objects.values_list("listing_id", "days_on_market"))
        self.assertEqual(days, {1: 10, 2: 5, 3: 0, 4: 0, 5: 0})

    def test_estimates_only_for_latest_date_and_bargain_share(self):
        for pk, est in ((1, -10.0), (2, -8.0), (3, -7.9), (4, 5.0), (5, None)):
            listing(pk, est=est)
        rows = [row(pk) for pk in range(1, 6)]
        self.silver(DAY, *rows)
        marts.build_day(DAY)
        # Оценка есть у четырёх, выгодных двое: граница -8 входит, объявление без оценки не считается.
        self.assertEqual(self.stats().bargain_share, 50.0)
        self.assertEqual(FactListingSnapshot.objects.get(listing_id=1).est_diff_pct, -10.0)
        self.assertIsNone(FactListingSnapshot.objects.get(listing_id=5).est_diff_pct)

        Property.objects.update(est_diff_pct=1.0)
        later = DAY + timedelta(days=1)
        self.silver(later, *rows)
        marts.build_day(later)
        self.assertEqual(FactListingSnapshot.objects.get(listing_id=1, date_id=marts.date_key(later)).est_diff_pct, 1.0)
        # Пересборка прошлой даты сохраняет прежнюю оценку, а не берёт сегодняшнюю.
        marts.build_day(DAY)
        self.assertEqual(FactListingSnapshot.objects.get(listing_id=1, date_id=marts.date_key(DAY)).est_diff_pct, -10.0)

    def test_no_estimates_gives_empty_bargain_share(self):
        self.silver(DAY, row(1))
        marts.build_day(DAY)
        self.assertIsNone(self.stats().bargain_share)

    def test_missing_silver_keeps_existing_rows(self):
        self.silver(DAY, row(1))
        marts.build_day(DAY)
        self.assertEqual(marts.build_day(DAY + timedelta(days=1))["snapshots"], 0)
        self.assertEqual(FactListingSnapshot.objects.count(), 1)

    def test_only_dirty_rows_build_snapshots_without_aggregates(self):
        self.silver(DAY, row(1, is_outlier=True))
        self.assertEqual(marts.build_day(DAY), {"snapshots": 1, "hex": 0, "district": 0})

    def test_silver_with_types_written_by_cleaning(self):
        frame = pd.DataFrame([row(1, duplicate_of_id=None), row(2, duplicate_of_id=1, rooms=None, floor=None)])
        for column in ("rooms", "floor", "floors_total", "duplicate_of_id"):
            frame[column] = frame[column].astype("Int64")
        for column in ("published_at", "first_seen_at"):
            frame[column] = pd.to_datetime(frame[column], utc=True)
        lake.write_silver(DAY, frame)
        self.assertEqual(marts.build_day(DAY)["snapshots"], 2)
        snapshots = FactListingSnapshot.objects.order_by("listing_id")
        self.assertEqual([s.is_clean for s in snapshots], [True, False])
        self.assertEqual(snapshots[1].property.rooms_group, "-")
        self.assertEqual(snapshots[0].days_on_market, 14)
        self.assertEqual(quality.build_quality(DAY)["completeness"]["rooms"], 50.0)

    def test_silver_with_missing_column_is_refused(self):
        bad = row(1)
        bad.pop("hex_r8")
        self.silver(DAY, bad)
        with self.assertRaisesMessage(ValueError, "hex_r8"):
            marts.build_day(DAY)

    def test_floor_groups_fit_the_field(self):
        self.silver(DAY, row(1, floor=1), row(2, floor=9), row(3, floor=4), row(4, floor=None),
                    row(5, floor=4, floors_total=None))
        marts.build_day(DAY)
        groups = dict(FactListingSnapshot.objects.values_list("listing_id", "property__floor_group"))
        self.assertEqual(groups, {1: "первый", 2: "последний", 3: "средний", 4: "-", 5: "-"})
        limit = DimProperty._meta.get_field("floor_group").max_length
        self.assertTrue(all(len(g) <= limit for g in groups.values()))

    def test_latest_date(self):
        self.assertIsNone(marts.latest_date())
        self.silver(DAY, row(1))
        marts.build_day(DAY)
        self.assertEqual(marts.latest_date(), DAY)


class BuildMonthlyTest(LakeCase):
    def monthly(self, basis="snapshot", scope="city", key="Бишкек", deal="sale", ptype="apartment", month=date(2026, 1, 1)):
        return FactMonthlyPrice.objects.get(basis=basis, scope=scope, key=key, deal_type=deal, property_type=ptype,
                                            month=month)

    def test_snapshot_basis_takes_last_snapshot_of_each_listing(self):
        self.silver(date(2026, 1, 10), row(1, ppm2=100.0), row(2, ppm2=300.0))
        self.silver(date(2026, 1, 20), row(1, ppm2=500.0))
        self.silver(date(2026, 2, 5), row(1, ppm2=700.0))
        for day in (date(2026, 1, 10), date(2026, 1, 20), date(2026, 2, 5)):
            marts.build_day(day)
        marts.build_monthly()
        january = self.monthly()
        # Январь: объявление 1 по снимку 20 числа (500), объявление 2 по снимку 10 числа (300).
        self.assertEqual((january.count, january.median_ppm2, january.p25, january.p75), (2, 400.0, 350.0, 450.0))
        self.assertEqual(self.monthly(month=date(2026, 2, 1)).median_ppm2, 700.0)
        self.assertEqual(self.monthly(scope="district", key="Джал").count, 2)
        self.assertEqual(self.monthly(scope="hex", key=HEX8).count, 2)
        self.assertFalse(FactMonthlyPrice.objects.filter(scope="hex", key__in=[HEX7, HEX9]).exists())

    def test_listing_marked_dirty_later_in_month_is_dropped(self):
        self.silver(date(2026, 1, 10), row(1, ppm2=100.0), row(2, ppm2=300.0))
        self.silver(date(2026, 1, 20), row(1, ppm2=100.0, duplicate_of_id=2), row(2, ppm2=300.0))
        marts.build_day(date(2026, 1, 10))
        marts.build_day(date(2026, 1, 20))
        marts.build_monthly()
        self.assertEqual((self.monthly().count, self.monthly().median_ppm2), (1, 300.0))

    def test_deal_and_type_are_not_mixed_and_all_is_explicit(self):
        self.silver(date(2026, 1, 10), row(1, ppm2=100.0), row(2, ppm2=300.0, property_type="house"),
                    row(3, ppm2=8.0, deal_type="rent"))
        marts.build_day(date(2026, 1, 10))
        marts.build_monthly()
        self.assertEqual(self.monthly().median_ppm2, 100.0)
        self.assertEqual(self.monthly(ptype="house").median_ppm2, 300.0)
        self.assertEqual((self.monthly(ptype="all").count, self.monthly(ptype="all").median_ppm2), (2, 200.0))
        self.assertEqual(self.monthly(deal="rent", ptype="all").median_ppm2, 8.0)

    def test_published_basis_uses_last_snapshot_and_publication_month(self):
        def moment(y, m, d, h=12):
            return datetime(y, m, d, h, tzinfo=tz.utc)

        listing(1, published=moment(2025, 11, 5))
        listing(2, published=moment(2025, 11, 25))
        # 31 декабря 20:00 UTC в Бишкеке уже 1 января: месяц считается по местному времени.
        listing(3, published=moment(2025, 12, 31, 20))
        listing(4, published=None)
        listing(5, published=moment(2025, 11, 7))
        listing(6, published=moment(2025, 11, 8))
        self.silver(date(2026, 1, 10), row(1, ppm2=9999.0), row(6, ppm2=9999.0))
        self.silver(date(2026, 1, 20), row(1, ppm2=100.0), row(2, ppm2=300.0), row(3, ppm2=500.0), row(4, ppm2=1.0),
                    row(5, ppm2=9999.0, is_outlier=True))
        marts.build_day(date(2026, 1, 10))
        marts.build_day(date(2026, 1, 20))
        marts.build_monthly()
        november = self.monthly("published", month=date(2025, 11, 1))
        self.assertEqual((november.count, november.median_ppm2), (2, 200.0))
        self.assertEqual(self.monthly("published", month=date(2026, 1, 1)).median_ppm2, 500.0)
        self.assertFalse(FactMonthlyPrice.objects.filter(basis="published", month=date(2025, 12, 1)).exists())

    def test_rebuild_is_idempotent(self):
        listing(1, published=datetime(2025, 11, 5, tzinfo=tz.utc))
        self.silver(DAY, row(1))
        marts.build_day(DAY)
        first = marts.build_monthly()
        count = FactMonthlyPrice.objects.count()
        self.assertEqual(marts.build_monthly(), first)
        self.assertEqual(FactMonthlyPrice.objects.count(), count)
        self.assertGreater(first["snapshot"], 0)
        self.assertGreater(first["published"], 0)

    def test_empty_warehouse(self):
        self.assertEqual(marts.build_monthly(), {"snapshot": 0, "published": 0})

    def test_one_month_rebuild_keeps_other_months(self):
        january, february = date(2026, 1, 10), date(2026, 2, 5)
        self.silver(january, row(1, ppm2=100.0))
        self.silver(february, row(1, ppm2=200.0))
        marts.build_day(january)
        marts.build_day(february)
        marts.build_monthly()
        total = FactMonthlyPrice.objects.count()
        self.silver(february, row(1, ppm2=300.0))
        marts.build_day(february)
        marts.build_monthly(february)
        self.assertEqual(FactMonthlyPrice.objects.count(), total)
        self.assertEqual(self.monthly().median_ppm2, 100.0)
        self.assertEqual(self.monthly(month=date(2026, 2, 1)).median_ppm2, 300.0)


NBKR_XML = ('<?xml version="1.0" encoding="windows-1251" ?>\n'
            '<CurrencyRates Name="Ежедневные курсы" Date="03.11.2026">'
            '<Currency ISOCode="EUR"><Nominal>1</Nominal><Value>98,1711</Value></Currency>'
            '<Currency ISOCode="USD"><Nominal>1</Nominal><Value>87,4498</Value></Currency>'
            '<Currency ISOCode="KZT"><Nominal>100</Nominal><Value>16,5</Value></Currency>'
            '</CurrencyRates>').encode("cp1251")


class ExternalTest(LakeCase):
    def test_parse_nbkr(self):
        self.assertEqual(external.parse_nbkr(NBKR_XML), {"date": date(2026, 11, 3), "usd_kgs": 87.4498})

    def test_parse_nbkr_refuses_bad_answers(self):
        for bad in (b"<html>503</html>", b"not xml", b'<CurrencyRates Date="03.11.2026"></CurrencyRates>',
                    b'<CurrencyRates Date="x"><Currency ISOCode="USD"><Nominal>1</Nominal><Value>8</Value></Currency>'
                    b'</CurrencyRates>'):
            with self.assertRaisesMessage(ValueError, "Нацбанк"):
                external.parse_nbkr(bad)

    def test_rates_format(self):
        good = "date,policy_rate,mortgage_rate\n2026-01-01,9.0,\n2026-02-01,9.5,14.2\n"
        self.assertEqual(external.parse_rates(good), [
            {"date": date(2026, 1, 1), "policy_rate": 9.0, "mortgage_rate": None},
            {"date": date(2026, 2, 1), "policy_rate": 9.5, "mortgage_rate": 14.2}])
        self.assertEqual(external.parse_rates("date,policy_rate,mortgage_rate\n"), [])
        cases = {"date;policy_rate;mortgage_rate\n": "через запятую",
                 "": "через запятую",
                 "date,policy_rate,mortgage_rate\n01.02.2026,9,1\n": "ГГГГ-ММ-ДД",
                 "date,policy_rate,mortgage_rate\n2026-01-01,девять,1\n": "не число",
                 "date,policy_rate,mortgage_rate\n2026-01-01,-1,1\n": "вне допустимых",
                 "date,policy_rate,mortgage_rate\n2026-01-01,9,5\n2026-01-01,9,5\n": "уже была",
                 "date,policy_rate,mortgage_rate\n2026-01-01,9,5,1\n": "строка 2"}
        for text, message in cases.items():
            with self.assertRaisesMessage(ValueError, message):
                external.parse_rates(text)

    def test_materials_format(self):
        good = "date,material,price_kgs,unit,source\n2026-01-01,brick,12.5,шт,Нацстатком\n2026-01-01,Цемент,9000,,\n"
        rows = external.parse_materials(good)
        self.assertEqual(rows[0], {"date": date(2026, 1, 1), "material": "brick", "price_kgs": 12.5, "unit": "шт",
                                   "source": "Нацстатком"})
        self.assertEqual((rows[1]["material"], rows[1]["unit"]), ("cement", "т"))
        cases = {"date,material\n": "через запятую",
                 "date,material,price_kgs,unit,source\n2026-01-01,золото,1,г,\n": "не из списка",
                 "date,material,price_kgs,unit,source\n2026-01-01,brick,,шт,\n": "не число",
                 "date,material,price_kgs,unit,source\n2026-01-01,brick,1,шт,\n2026-01-01,кирпич,2,шт,\n": "уже был"}
        for text, message in cases.items():
            with self.assertRaisesMessage(ValueError, message):
                external.parse_materials(text)

    def test_shipped_csv_files_hold_only_headers(self):
        self.assertEqual(external.parse_rates("date,policy_rate,mortgage_rate\n"), [])
        self.assertEqual(external.parse_materials("date,material,price_kgs,unit,source\n"), [])

    def run_load(self, load, path):
        run = mock.Mock(rows=0, message="")
        load(DAY, run, path=path)
        return run

    def csv_file(self, text):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "file.csv"
        path.write_text(text, encoding="utf-8")
        return path

    def test_rates_keep_usd_rate_of_same_day(self):
        marts.dim_date(date(2026, 1, 1))
        FactMacro.objects.create(date_id=20260101, usd_kgs=87.0)
        path = self.csv_file("date,policy_rate,mortgage_rate\n2026-01-01,9.0,\n")
        self.assertEqual(self.run_load(external.load_rates, path).rows, 1)
        self.run_load(external.load_rates, path)
        macro = FactMacro.objects.get(date_id=20260101)
        self.assertEqual((macro.usd_kgs, macro.policy_rate, macro.mortgage_rate), (87.0, 9.0, None))

    def test_materials_are_idempotent_and_replace_demo_series(self):
        external.ensure_materials()
        self.assertEqual(DimMaterial.objects.count(), 5)
        marts.dim_date(date(2025, 12, 1))
        FactMaterialPrice.objects.create(date_id=20251201, material=DimMaterial.objects.get(code="brick"), price_kgs=1,
                                         unit="шт", source="demo")
        FactMaterialPrice.objects.create(date_id=20251201, material=DimMaterial.objects.get(code="cement"), price_kgs=1,
                                         unit="т", source="demo")
        path = self.csv_file("date,material,price_kgs,unit,source\n2026-01-01,brick,12.5,шт,Нацстатком\n")
        self.run_load(external.load_materials, path)
        self.run_load(external.load_materials, path)
        self.assertEqual(FactMaterialPrice.objects.filter(material__code="brick").get().price_kgs, 12.5)
        self.assertEqual(FactMaterialPrice.objects.filter(material__code="cement", source="demo").count(), 1)

    def test_real_rates_replace_demo_series(self):
        marts.dim_date(date(2025, 12, 1))
        FactMacro.objects.create(date_id=20251201, usd_kgs=85.0, policy_rate=9.0, source="demo")
        self.run_load(external.load_rates, self.csv_file("date,policy_rate,mortgage_rate\n"))
        self.assertTrue(FactMacro.objects.filter(source="demo").exists())
        self.run_load(external.load_rates, self.csv_file("date,policy_rate,mortgage_rate\n2026-01-01,9.0,\n"))
        self.assertEqual(list(FactMacro.objects.values_list("date_id", "source")), [(20260101, "")])

    def test_usd_rate_stays_in_bronze_while_demo_series_exists(self):
        marts.dim_date(date(2025, 12, 1))
        FactMacro.objects.create(date_id=20251201, usd_kgs=85.0, source="demo")
        with mock.patch.object(external.requests, "get", return_value=mock.Mock(content=NBKR_XML)):
            self.assertEqual(external.load_all(DAY, [external.SERIES[0]]), {})
        self.assertEqual(list(FactMacro.objects.values_list("date_id", "source")), [(20251201, "demo")])
        self.assertTrue(lake.read_bronze("nbkr", DAY))
        self.assertIn("демо", PipelineRun.objects.get(task="usd_kgs").message)

    def test_empty_files_add_no_values(self):
        path = self.csv_file("date,material,price_kgs,unit,source\n")
        self.assertIn("не загружены", self.run_load(external.load_materials, path).message)
        self.assertFalse(FactMaterialPrice.objects.exists())
        self.assertEqual(DimMaterial.objects.count(), 5)

    def test_failure_of_one_series_does_not_stop_others(self):
        calls = []

        def broken(day, run):
            raise RuntimeError("нет связи")

        def good(day, run):
            calls.append(day)
            run.rows = 3

        failed = external.load_all(DAY, [("usd_kgs", "nbkr", broken), ("rates", "rates", good)])
        self.assertEqual(failed, {"usd_kgs": "нет связи"})
        self.assertEqual(calls, [DAY])
        self.assertEqual(PipelineRun.objects.get(task="usd_kgs").status, "failed")
        self.assertEqual(PipelineRun.objects.get(task="rates").status, "success")

    def test_usd_rate_is_saved_on_date_from_file_with_raw_bronze(self):
        answer = mock.Mock(content=NBKR_XML)
        with mock.patch.object(external.requests, "get", return_value=answer) as get:
            failed = external.load_all(DAY, [external.SERIES[0]])
        self.assertEqual(failed, {})
        self.assertEqual(FactMacro.objects.get(date_id=20261103).usd_kgs, 87.4498)
        self.assertEqual(lake.read_bronze("nbkr", DAY)[0]["payload"]["xml"], NBKR_XML.decode("cp1251"))
        self.assertNotIn("@", get.call_args.kwargs["headers"]["User-Agent"])


def fill_snapshots(day, recent, base, deal="sale", area=None):
    """Снимки за неделю и за 4 предыдущие недели: один снимок на объявление."""
    marts.dim_date(day)
    key = marts.date_key(day)
    old = day - timedelta(days=20)
    marts.dim_date(old)
    old_key = marts.date_key(old)
    location, _ = DimLocation.objects.get_or_create(city="Бишкек", geo_precision="exact")
    prop, _ = DimProperty.objects.get_or_create(property_type="apartment", rooms_group="2", floor_group="-",
                                                condition="good", material="brick")
    source, _ = DimSource.objects.get_or_create(code="house", defaults={"name": "house.kg"})
    start = (FactListingSnapshot.objects.order_by("-listing_id").values_list("listing_id", flat=True).first() or 0) + 1
    rows = [(start + i, key, p) for i, p in enumerate(recent)]
    rows += [(start + len(recent) + i, old_key, p) for i, p in enumerate(base)]
    FactListingSnapshot.objects.bulk_create([
        FactListingSnapshot(listing_id=pk, date_id=date_id, location=location, property=prop, source=source,
                            deal_type=deal, price_usd=p * 50, area=area or 50.0, price_per_m2=p)
        for pk, date_id, p in rows])


class QualityTest(LakeCase):
    def test_shares_on_known_rows(self):
        # 10 строк: 2 дубликата; из 8 уникальных 1 выброс, 1 подозрительная точка, 1 только с районом.
        rows = [row(1, duplicate_of_id=5), row(2, duplicate_of_id=5), row(3, is_outlier=True), row(4, geo_suspect=True),
                row(5, geo_precision="district", hex_r7="", hex_r8="", hex_r9="")]
        rows += [row(i, rooms=None, floor=None, condition="unknown", material=None) for i in range(6, 11)]
        self.silver(DAY, *rows)
        for i in range(3):
            RejectedListing.objects.create(source="house", external_id=f"r{i}", reason="no_house_number", seen_on=DAY)
        RejectedListing.objects.create(source="lalafo", external_id="r9", reason="no_address", seen_on=DAY)
        RejectedListing.objects.create(source="house", external_id="old", reason="no_address",
                                       seen_on=DAY - timedelta(days=3))
        RejectedListing.objects.create(source="house", external_id="older", reason="no_address",
                                       seen_on=DAY - timedelta(days=7))
        m = quality.build_quality(DAY)

        self.assertEqual((m["viewed"], m["accepted"]), (14, 10))
        self.assertEqual(m["duplicates_share"], 20.0)
        self.assertEqual(m["outliers_share"], 12.5)
        self.assertEqual(m["reliable_geo_share"], 75.0)  # 6 из 8: без подозрительной и без точности «район»
        self.assertEqual(m["completeness"], {"price": 100.0, "area": 100.0, "rooms": 50.0, "floor": 50.0,
                                             "condition": 50.0, "material": 50.0})
        self.assertEqual(m["counts"]["house"], {"viewed": 13, "accepted": 10, "rejected": 3})
        self.assertEqual(m["counts"]["lalafo"], {"viewed": 1, "accepted": 0, "rejected": 1})

        reasons = {r["code"]: r for r in m["rejected"]["day"]["reasons"]}
        self.assertEqual(m["rejected"]["day"]["total"], 4)
        self.assertEqual((reasons["no_house_number"]["count"], reasons["no_house_number"]["share"]), (3, 21.43))
        self.assertEqual((reasons["no_address"]["count"], reasons["outside_city"]["count"]), (1, 0))
        week = {r["code"]: r for r in m["rejected"]["week"]["reasons"]}
        self.assertEqual((m["rejected"]["week"]["total"], m["rejected"]["week"]["viewed"]), (5, 15))
        self.assertEqual(week["no_address"]["count"], 2)

    def test_no_silver_gives_no_numbers(self):
        m = quality.build_quality(DAY)
        self.assertEqual(m["viewed"], 0)
        for name in ("reliable_geo_share", "duplicates_share", "outliers_share"):
            self.assertIsNone(m[name])
        self.assertEqual(set(m["completeness"].values()), {None})
        self.assertIsNone(m["rejected"]["day"]["share"])

    def test_review_counts_only_open_tasks(self):
        ReviewItem.objects.create(kind="duplicate", key="a")
        ReviewItem.objects.create(kind="duplicate", key="b")
        ReviewItem.objects.create(kind="address", key="c", status="confirmed")
        m = quality.build_quality(DAY)
        self.assertEqual(m["review_open"], {"duplicate": 2, "district": 0, "address": 0})

    @override_settings(ENABLED_SOURCES=["house", "lalafo"])
    def test_freshness_from_pipeline_runs(self):
        finished = datetime(2026, 3, 15, 0, 0, tzinfo=tz.utc)
        for source, status, moment in (("house", "success", finished), ("house", "failed", finished + timedelta(hours=5))):
            run = PipelineRun.objects.create(dag="ingest_listings", task="ingest", run_date=DAY, source=source,
                                             status=status)
            PipelineRun.objects.filter(pk=run.pk).update(finished_at=moment)
        hours = quality.build_quality(DAY)["freshness_hours"]
        # Конец 15 марта в Бишкеке: 18:00 UTC. Неудачный запуск свежесть не обновляет.
        self.assertEqual(hours, {"house": 18.0, "lalafo": None})

    def test_drift_found_on_shifted_prices(self):
        rng = np.random.default_rng(1)
        fill_snapshots(DAY, rng.normal(2000, 50, 60), rng.normal(1000, 50, 200))
        drift = quality.build_quality(DAY)
        price = drift["drift"]["sale"]["price_per_m2"]
        self.assertEqual((price["statistic"], price["drifted"], price["status"]), (1.0, True, "дрейф"))
        self.assertEqual((price["n_recent"], price["n_base"]), (60, 200))
        self.assertLess(price["pvalue"], 0.01)
        self.assertTrue(drift["drift_detected"])
        # Площадь у всех одинакова, поэтому её распределение не менялось.
        self.assertEqual(drift["drift"]["sale"]["area"]["status"], "нет дрейфа")

    def test_no_drift_on_same_distribution(self):
        rng = np.random.default_rng(2)
        fill_snapshots(DAY, rng.normal(1000, 50, 200), rng.normal(1000, 50, 200))
        m = quality.build_quality(DAY)
        self.assertFalse(m["drift"]["sale"]["price_per_m2"]["drifted"])
        self.assertFalse(m["drift_detected"])

    def test_small_sample_says_so(self):
        rng = np.random.default_rng(3)
        fill_snapshots(DAY, rng.normal(2000, 50, 29), rng.normal(1000, 50, 200))
        price = quality.build_quality(DAY)["drift"]["sale"]["price_per_m2"]
        self.assertEqual((price["status"], price["drifted"], price["statistic"]), ("мало данных", None, None))

    def test_drift_keeps_sale_and_rent_apart(self):
        rng = np.random.default_rng(4)
        fill_snapshots(DAY, rng.normal(1000, 50, 100), rng.normal(1000, 50, 100))
        fill_snapshots(DAY, rng.normal(8, 1, 100), rng.normal(8, 1, 100), deal="rent")
        m = quality.build_quality(DAY)["drift"]
        self.assertFalse(m["sale"]["price_per_m2"]["drifted"])
        self.assertFalse(m["rent"]["price_per_m2"]["drifted"])

    def test_daily_repeats_of_a_listing_count_once_in_drift(self):
        marts.dim_date(DAY)
        location = DimLocation.objects.create(city="Бишкек", geo_precision="exact")
        prop = DimProperty.objects.create(property_type="apartment", rooms_group="2", floor_group="-",
                                          condition="good", material="brick")
        source = DimSource.objects.create(code="house", name="house.kg")
        snapshots = []
        for offset in range(7):
            day = DAY - timedelta(days=offset)
            marts.dim_date(day)
            snapshots += [FactListingSnapshot(listing_id=pk, date_id=marts.date_key(day), location=location, property=prop,
                                              source=source, deal_type="sale", price_usd=1, area=1, price_per_m2=1)
                          for pk in range(10)]
        FactListingSnapshot.objects.bulk_create(snapshots)
        self.assertEqual(quality.build_quality(DAY)["drift"]["sale"]["price_per_m2"]["n_recent"], 10)

    def test_stored_metrics_are_read_back_and_replaced(self):
        self.assertIsNone(quality.get_quality())
        self.silver(DAY, row(1))
        quality.build_quality(DAY)
        quality.build_quality(DAY)
        quality.build_quality(DAY - timedelta(days=1))
        self.assertEqual(QualityDaily.objects.count(), 2)
        self.assertEqual(quality.get_quality()["date"], DAY.isoformat())
        self.assertEqual(quality.get_quality(DAY - timedelta(days=1))["viewed"], 0)
        self.assertIsNone(quality.get_quality(DAY + timedelta(days=1)))
        self.assertEqual([m["date"] for m in quality.quality_history()],
                         [(DAY - timedelta(days=1)).isoformat(), DAY.isoformat()])


class PipelineTest(LakeCase):
    def run_pipeline(self, side_effect=None):
        with mock.patch("warehouse.management.commands.pipeline.call_command", side_effect=side_effect) as command:
            try:
                call_command("pipeline", f"--date={DAY}", stdout=StringIO(), stderr=StringIO())
                error = None
            except CommandError as e:
                error = e
        return [c.args[0] for c in command.call_args_list], error

    def summary(self):
        return PipelineRun.objects.get(dag="pipeline")

    @override_settings(ENABLED_SOURCES=[])
    def test_ingest_is_skipped_when_no_source_is_enabled(self):
        out = StringIO()
        with mock.patch("warehouse.management.commands.pipeline.call_command") as command:
            call_command("pipeline", f"--date={DAY}", stdout=out, stderr=StringIO())
        self.assertEqual([c.args[0] for c in command.call_args_list],
                         ["clean", "external_data", "build_marts", "quality_report", "train_models", "forecast"])
        self.assertIn("ни один источник не включён", out.getvalue())
        self.assertIn("ingest: пропущен", self.summary().message)
        self.assertEqual(self.summary().status, "success")
        # Строка с task=ingest означала бы для сайта свежие данные, которых не было.
        self.assertFalse(PipelineRun.objects.filter(task="ingest").exists())

    @override_settings(ENABLED_SOURCES=["house"])
    def test_all_steps_run_in_order_with_the_date(self):
        with mock.patch("warehouse.management.commands.pipeline.call_command") as command:
            call_command("pipeline", f"--date={DAY}", stdout=StringIO(), stderr=StringIO())
        self.assertEqual([c.args[0] for c in command.call_args_list],
                         ["ingest", "clean", "external_data", "build_marts", "quality_report", "train_models", "forecast"])
        self.assertEqual({c.args[1] for c in command.call_args_list}, {f"--date={DAY}"})

    @override_settings(ENABLED_SOURCES=["house"])
    def test_failed_step_stops_only_dependent_steps(self):
        def fail_clean(step, *args, **kwargs):
            if step == "clean":
                raise RuntimeError("разбор упал")

        called, error = self.run_pipeline(fail_clean)
        self.assertEqual(called, ["ingest", "clean", "external_data", "quality_report"])
        self.assertIn("разбор упал", str(error))
        run = self.summary()
        self.assertEqual(run.status, "failed")
        self.assertIn("clean: сбой", run.message)
        self.assertIn("build_marts: не запущен", run.message)
        self.assertIn("разбор упал", run.message)

    @override_settings(ENABLED_SOURCES=["house"])
    def test_failed_ingest_blocks_chain_but_not_external_data(self):
        def fail_ingest(step, *args, **kwargs):
            if step == "ingest":
                raise RuntimeError("нет сети")

        called, _ = self.run_pipeline(fail_ingest)
        self.assertEqual(called, ["ingest", "external_data", "quality_report"])
        self.assertIn("clean: не запущен", self.summary().message)
        self.assertIn("build_marts: не запущен", self.summary().message)

    @override_settings(ENABLED_SOURCES=["house"])
    def test_suspicious_ingest_stops_the_chain(self):
        def suspicious(step, *args, **kwargs):
            if step == "ingest":
                PipelineRun.objects.create(dag="ingest_listings", task="ingest", run_date=DAY, source="house",
                                           status="suspicious")
                raise CommandError("house: получено меньше половины")

        called, error = self.run_pipeline(suspicious)
        self.assertIn("меньше половины", str(error))
        self.assertEqual(called, ["ingest", "external_data", "quality_report"])
        self.assertIn("ingest: подозрительно", self.summary().message)

    @override_settings(ENABLED_SOURCES=["house", "lalafo"])
    def test_failed_source_does_not_stop_what_other_source_collected(self):
        def one_source_fails(step, *args, **kwargs):
            if step == "ingest":
                PipelineRun.objects.create(dag="ingest_listings", task="ingest", run_date=DAY, source="house",
                                           status="success")
                PipelineRun.objects.create(dag="ingest_listings", task="ingest", run_date=DAY, source="lalafo",
                                           status="failed")
                raise CommandError("lalafo: нет сети")

        called, error = self.run_pipeline(one_source_fails)
        self.assertEqual(called, ["ingest", "clean", "external_data", "build_marts", "quality_report", "train_models", "forecast"])
        self.assertIn("lalafo", str(error))
        self.assertIn("ingest: частично", self.summary().message)
        self.assertEqual(self.summary().status, "failed")

    @override_settings(ENABLED_SOURCES=["house", "lalafo"])
    def test_one_suspicious_source_does_not_stop_the_other(self):
        def mixed(step, *args, **kwargs):
            if step == "ingest":
                PipelineRun.objects.create(dag="ingest_listings", task="ingest", run_date=DAY, source="house",
                                           status="suspicious")
                PipelineRun.objects.create(dag="ingest_listings", task="ingest", run_date=DAY, source="lalafo",
                                           status="success")

        called, _ = self.run_pipeline(mixed)
        self.assertIn("build_marts", called)


class CommandsTest(LakeCase):
    def test_build_marts_and_quality_report_on_real_silver(self):
        self.silver(DAY, row(1), row(2, ppm2=1500.0))
        out = StringIO()
        call_command("build_marts", f"--date={DAY}", stdout=out)
        call_command("quality_report", f"--date={DAY}", stdout=out)
        self.assertEqual(FactListingSnapshot.objects.count(), 2)
        self.assertEqual(PipelineRun.objects.get(task="build_marts").rows, 2)
        self.assertEqual(quality.get_quality(DAY)["accepted"], 2)

    def test_build_marts_without_silver_says_so(self):
        out = StringIO()
        call_command("build_marts", f"--date={DAY}", stdout=out)
        self.assertIn("silver", out.getvalue())
        self.assertEqual(PipelineRun.objects.get(task="build_marts").status, "success")

    def test_external_data_reports_failed_series_after_loading_others(self):
        with mock.patch.object(external.requests, "get", side_effect=external.requests.ConnectionError("нет сети")), \
                mock.patch.object(external.time, "sleep"):
            with self.assertRaisesMessage(CommandError, "usd_kgs"):
                call_command("external_data", f"--date={DAY}", stdout=StringIO())
        statuses = dict(PipelineRun.objects.filter(dag="external_data").values_list("task", "status"))
        self.assertEqual(statuses, {"usd_kgs": "failed", "rates": "success", "materials": "success"})
        self.assertEqual(DimMaterial.objects.count(), 5)

    def test_bench_writes_result_file_without_pretending_on_spark(self):
        out = StringIO()
        with mock.patch("warehouse.management.commands.bench_engines.spark_session", side_effect=ImportError("нет pyspark")):
            call_command("bench_engines", "--rows=500", stdout=out)
        data = json.loads((settings.DATA_DIR / "bench.json").read_text(encoding="utf-8"))
        self.assertIn("синтетическая нагрузка", data["note"])
        by_engine = {r["engine"]: r for r in data["results"]}
        self.assertGreater(by_engine["pandas"]["groups"], 0)
        self.assertIsNotNone(by_engine["pandas"]["seconds"])
        self.assertIsNone(by_engine["spark"]["seconds"])
        self.assertIn("нет pyspark", by_engine["spark"]["error"])


class RunScriptTest(LakeCase):
    """Команды заменены записью вызовов: сайт не поднимается, в сеть никто не ходит."""

    def run_main(self):
        out = StringIO()
        with mock.patch.object(run_script, "call_command") as command, \
                mock.patch.object(run_script, "update_in_background") as background, \
                mock.patch("builtins.print", side_effect=lambda *a: out.write(" ".join(a) + "\n")):
            run_script.main()
        return [c.args[0] for c in command.call_args_list], background.called, out.getvalue()

    def ingest_finished(self, hours_ago):
        run = PipelineRun.objects.create(dag="ingest_listings", task="ingest", run_date=DAY, source="house",
                                         status="success")
        moment = timezone.now() - timedelta(hours=hours_ago)
        PipelineRun.objects.filter(pk=run.pk).update(finished_at=moment)

    @override_settings(ENABLED_SOURCES=[])
    def test_empty_base_without_sources_gets_labelled_demo_data(self):
        commands, background, out = self.run_main()
        self.assertEqual(commands, ["migrate", "seed_demo", "quality_report", "train_models", "forecast", "train_chat",
                                    "runserver"])
        self.assertFalse(background)
        self.assertIn("демонстрационные", out)
        self.assertIn("GEODOM_SOURCES", out)

    @override_settings(ENABLED_SOURCES=["house"])
    def test_empty_base_with_source_updates_in_background_and_starts_site(self):
        commands, background, _ = self.run_main()
        self.assertEqual(commands, ["migrate", "runserver"])
        self.assertTrue(background)

    @override_settings(ENABLED_SOURCES=["house"])
    def test_data_is_refreshed_only_when_older_than_20_hours(self):
        listing(1)
        self.ingest_finished(19)
        self.assertFalse(self.run_main()[1])
        PipelineRun.objects.all().delete()
        self.ingest_finished(21)
        self.assertTrue(self.run_main()[1])

    @override_settings(ENABLED_SOURCES=["house"])
    def test_demo_ingest_runs_do_not_count_as_fresh_real_data(self):
        listing(1)
        PipelineRun.objects.create(dag="ingest_listings", task="ingest", run_date=DAY, source="demo", status="success",
                                   finished_at=timezone.now())
        self.assertTrue(self.run_main()[1])

    @override_settings(ENABLED_SOURCES=[])
    def test_existing_data_without_sources_starts_site_only(self):
        listing(1)
        commands, background, _ = self.run_main()
        self.assertEqual(commands, ["migrate", "runserver"])
        self.assertFalse(background)

    @override_settings(ENABLED_SOURCES=[])
    def test_admin_password_is_printed_once(self):
        listing(1)
        first = self.run_main()[2]
        self.assertIn("admin", first)
        self.assertTrue(get_user_model().objects.get(username="admin").is_superuser)
        self.assertNotIn("admin", self.run_main()[2])
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_background_update_runs_pipeline_and_survives_failure(self):
        with mock.patch.object(run_script.threading, "Thread") as thread, \
                mock.patch.object(run_script, "call_command", side_effect=RuntimeError("сбой")) as command, \
                mock.patch.object(run_script.connections, "close_all"), \
                mock.patch("builtins.print") as printed:
            run_script.update_in_background()
            thread.call_args.kwargs["target"]()
        thread.return_value.start.assert_called_once()
        command.assert_called_once_with("pipeline")
        self.assertIn("сбой", printed.call_args.args[0])


class AdminTest(TestCase):
    def test_changelists_open_without_add_button(self):
        self.client.force_login(get_user_model().objects.create_superuser("admin", password="x"))
        PipelineRun.objects.create(dag="pipeline", task="pipeline", run_date=DAY)
        QualityDaily.objects.create(date=DAY)
        for name in ("pipelinerun", "qualitydaily"):
            response = self.client.get(reverse(f"admin:warehouse_{name}_changelist"))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, f"warehouse/{name}/add/")
        self.assertContains(self.client.get(reverse("admin:warehouse_pipelinerun_changelist")), "Журнал запусков")

    def test_runs_and_quality_are_read_only(self):
        request = mock.Mock()
        for model in (PipelineRun, QualityDaily):
            model_admin = admin.site._registry[model]
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_change_permission(request))
            self.assertFalse(model_admin.has_delete_permission(request))


# --- экраны, очередь, отчёты, API

KEY = marts.date_key(DAY)


def district_row(name, count=10, ppm2=1000.0, deal="sale", rooms="all", ptype="all", bargain=None):
    return FactDistrictPriceDaily.objects.create(
        district=name, date_id=KEY, deal_type=deal, property_type=ptype, rooms_group=rooms, count=count, median_ppm2=ppm2,
        p25=ppm2 * 0.9, p75=ppm2 * 1.1, mean_ppm2=ppm2, median_area=50.0, median_price=ppm2 * 50, bargain_share=bargain)


def month_row(month, ppm2, count=10, basis="snapshot", deal="sale", key="Бишкек", scope="city", ptype="all"):
    return FactMonthlyPrice.objects.create(scope=scope, key=key, deal_type=deal, property_type=ptype, month=month, count=count,
                                           median_ppm2=ppm2, p25=ppm2 * 0.9, p75=ppm2 * 1.1, basis=basis)


def snapshot(pk, ppm2=1000.0, deal="sale", condition="good", material="brick", district="Джал", clean=True, hex8=HEX8):
    location, _ = DimLocation.objects.get_or_create(hex_r7=HEX7, hex_r8=hex8, hex_r9=HEX9, district=district, city="Бишкек",
                                                    geo_precision="exact")
    prop, _ = DimProperty.objects.get_or_create(property_type="apartment", rooms_group="2", floor_group="средний",
                                                condition=condition, material=material, builder="", complex_name="")
    source, _ = DimSource.objects.get_or_create(code="house", defaults={"name": "house.kg"})
    return FactListingSnapshot.objects.create(listing_id=pk, date_id=KEY, location=location, property=prop, source=source,
                                              deal_type=deal, price_usd=ppm2 * 50, area=50, price_per_m2=ppm2, is_clean=clean)


SCREENS = ["market", "market_districts", "market_premiums", "market_dynamics", "market_construction", "market_compare", "quality"]
REPORTS = ["market", "quality", "models", "limits", "how"]


class ScreensCase(LakeCase):
    client_class = StaffClient  # экраны рынка и отчёты — раздел Pro, качество — администратора

    def fill(self):
        marts.dim_date(DAY)
        district_row("Бишкек", count=30, ppm2=1200.0)
        district_row("Бишкек", count=12, ppm2=15.0, deal="rent")
        district_row("Бишкек", count=20, ppm2=1250.0, rooms="1")
        district_row("Бишкек", count=3, ppm2=900.0, rooms="4+")
        district_row("Центр", count=20, ppm2=2000.0)
        district_row("Джал", count=8, ppm2=1000.0)
        district_row("Тунгуч", count=4, ppm2=777.0)
        for i in range(8):
            snapshot(i + 1, ppm2=1000.0 + i)


class ScreenPagesTest(ScreensCase):
    def test_empty_base_opens_every_page(self):
        for name in SCREENS:
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200, name)
            self.assertContains(response, "ет данных")
        self.assertEqual(self.client.get(reverse("reports")).status_code, 200)
        for slug in REPORTS:
            self.assertEqual(self.client.get(reverse("report", args=[slug])).status_code, 200, slug)
        self.assertEqual(self.client.get(reverse("report", args=["nothing"])).status_code, 404)

    def test_filled_base_opens_every_page(self):
        self.fill()
        for name in SCREENS:
            for query in ("", "?deal=rent", "?deal=rent&ptype=house&period=12", "?ptype=commercial", "?deal=xxx&ptype=xxx&period=xxx&on=xxx"):
                self.assertEqual(self.client.get(reverse(name) + query).status_code, 200, name + query)
        for slug in REPORTS:
            self.assertEqual(self.client.get(reverse("report", args=[slug])).status_code, 200, slug)

    def test_period_filters_change_what_is_shown(self):
        self.fill()
        earlier = marts.dim_date(date(2026, 2, 1))
        FactDistrictPriceDaily.objects.create(district="Бишкек", date=earlier, deal_type="sale", property_type="all", rooms_group="all", count=9,
                                              median_ppm2=1111.0, p25=1000.0, p75=1200.0, mean_ppm2=1111.0)
        latest = self.client.get(reverse("market"))
        chosen = self.client.get(reverse("market"), {"on": "2026-02-01"})
        self.assertEqual(latest.context["f"].day, DAY)
        self.assertEqual(chosen.context["f"].day, date(2026, 2, 1))
        self.assertContains(chosen, dash.num(1111))
        for i in range(10):
            month_row(dash.shift_month(date(2025, 1, 1), i), 1000.0 + i)
        self.assertEqual(len(dash.monthly("sale", months=6)["points"]), 6)
        self.assertEqual(len(dash.monthly("sale")["points"]), 10)

    def test_dashboards_do_not_read_listings(self):
        """Раздел 13, правило 4: дашборд обращается только к витринам."""
        self.fill()
        for build in (dash.market, dash.districts, dash.premiums, dash.dynamics, dash.construction):
            with CaptureQueriesContext(connection) as queries:
                build(dash.parse({}))
            self.assertFalse([q["sql"] for q in queries if "realty_property" in q["sql"]], build.__name__)

    def test_few_listings_show_words_instead_of_number(self):
        self.fill()
        response = self.client.get(reverse("market_districts"))
        self.assertContains(response, '<span class="few">мало данных</span>')
        table = response.context["table"]
        row = next(r for r in table.rows if r[0].value == "Тунгуч")
        self.assertEqual(row[2], dash.FEW)
        self.assertNotIn("777", table.twin[-1])

    def test_few_listings_on_figures(self):
        marts.dim_date(DAY)
        district_row("Бишкек", count=4, ppm2=1234.0)
        response = self.client.get(reverse("market"))
        self.assertContains(response, "мало данных")
        self.assertNotContains(response, dash.num(1234))

    def test_sale_and_rent_are_separate(self):
        self.fill()
        sale = self.client.get(reverse("market"))
        rent = self.client.get(reverse("market"), {"deal": "rent"})
        self.assertContains(sale, dash.num(1200))
        self.assertNotContains(sale, "$/м² в мес")
        self.assertContains(rent, "$/м² в мес")
        self.assertContains(rent, "15,0")
        self.assertNotContains(rent, dash.num(1200))

    def test_published_series_is_labelled_preliminary(self):
        marts.dim_date(DAY)
        district_row("Бишкек", count=30)
        for m in range(1, 4):
            month_row(date(2026, m, 1), 1000.0 + m, basis="published")
        response = self.client.get(reverse("market_dynamics"))
        self.assertContains(response, "смещение выживших")
        self.assertContains(response, "предварительно")

    def test_snapshot_series_is_preferred_and_not_labelled(self):
        marts.dim_date(DAY)
        district_row("Бишкек", count=30)
        for m in range(1, 5):
            month_row(date(2026, m, 1), 1000.0 + m)
            month_row(date(2026, m, 1), 500.0, basis="published")
        self.assertNotContains(self.client.get(reverse("market_dynamics")), "смещение выживших")

    def test_short_history_is_said_plainly(self):
        self.fill()
        month_row(date(2026, 3, 1), 1000.0)
        self.assertContains(self.client.get(reverse("market")), "Истории мало")
        self.assertContains(self.client.get(reverse("market_dynamics")), "Истории мало")

    def test_incomplete_last_month_is_left_out_of_headline(self):
        self.fill()
        for m, ppm2 in ((1, 1000.0), (2, 1100.0), (3, 2000.0)):
            month_row(date(2026, m, 1), ppm2)
        block = dash.market(dash.parse({}))["line"]
        self.assertIn("+10,0%", block["title"])
        self.assertIn("неполный", block["note"])

    def test_construction_without_series_explains_what_to_fill(self):
        self.fill()
        pro = ProClient()  # проверка признака — служебная страница, подписчику Pro её не показываем
        self.assertIn(reverse("login"), pro.get(reverse("market_construction"))["Location"])
        response = self.client.get(reverse("market_construction"))
        self.assertContains(response, "Цен на материалы пока нет")
        self.assertNotContains(response, "manage.py")

    def test_construction_warns_about_correlation(self):
        self.fill()
        external.ensure_materials()
        material = DimMaterial.objects.get(code="brick")
        for i in range(14):
            month = dash.shift_month(date(2025, 1, 1), i)
            FactMaterialPrice.objects.create(date=marts.dim_date(month), material=material, price_kgs=100.0 + i, unit="шт")
            month_row(month, 1000.0 + 5 * i)
        response = self.client.get(reverse("market_construction"))
        self.assertContains(response, "связь, а не причину")
        self.assertContains(response, "14")
        self.assertContains(response, "1,00")

    def test_bargain_share_appears_with_estimates(self):
        self.fill()
        self.assertContains(self.client.get(reverse("market_districts")), "Модель оценки ещё не обучена")
        FactDistrictPriceDaily.objects.filter(district="Центр").update(bargain_share=12.5)
        FactDistrictPriceDaily.objects.filter(district="Джал").update(bargain_share=30.0)
        response = self.client.get(reverse("market_districts"))
        self.assertNotContains(response, "Модель оценки ещё не обучена")
        self.assertContains(response, "Больше всего выгодных предложений в районе Джал: 30%")

    def test_forecast_is_shown_with_interval_and_label(self):
        self.fill()
        for m in range(1, 5):
            month_row(date(2025, m, 1), 1000.0 + m)
        self.assertContains(self.client.get(reverse("market_dynamics")), "Прогноза пока нет")
        FactForecast.objects.create(scope="city", key="Бишкек", deal_type="sale", target_month=date(2025, 7, 1), horizon=3, ppm2_pred=1100.0,
                                    ppm2_low=1000.0, ppm2_high=1200.0, model_version="v9", algorithm="ets", quality="naive_only", created_on=DAY)
        response = self.client.get(reverse("market_dynamics"))
        self.assertContains(response, "только наивный прогноз")
        self.assertContains(response, "не гарантия цены")
        self.assertContains(response, "v9")

    def test_macro_series_share_one_base_month(self):
        self.fill()
        for m in range(1, 6):
            month_row(date(2025, m, 1), 1000.0 + 10 * m)
            FactMacro.objects.create(date=marts.dim_date(date(2025, m, 1)), usd_kgs=80.0 + m, policy_rate=None if m == 1 else 10.0)
        block = dash.dynamics(dash.parse({}))["macro"]
        rows = block["table"].rows
        self.assertEqual(block["table"].titles[:2], ["Месяц", "Цена за м², индекс"])
        self.assertEqual(rows[0][0], date(2025, 2, 1))
        self.assertEqual(rows[0][1:], [100, 100, 100])
        self.assertIsNotNone(block["svg"])

    def test_builders_absent_is_said_plainly(self):
        self.fill()
        self.assertContains(self.client.get(reverse("market_premiums")), "нет поля «застройщик»")

    def test_compare_two_districts(self):
        self.fill()
        self.assertContains(self.client.get(reverse("market_compare"), {"item": "Центр"}), "нужно хотя бы два")
        response = self.client.get(reverse("market_compare"), {"item": ["Центр", "Джал", "Тунгуч", "Неизвестный"]})
        self.assertEqual(response.context["chosen"], ["Центр", "Джал", "Тунгуч"])
        self.assertEqual(response.context["table"].titles, ["Показатель", "Центр", "Джал", "Тунгуч", "Весь город"])
        self.assertContains(response, dash.num(2000))
        text = self.client.get(reverse("market_compare"), {"item": ["Центр", "Джал"], "format": "csv"}).content.decode("utf-8-sig")
        self.assertIn("Показатель;Центр;Джал;Весь город", text)
        self.assertIn("Объявлений;20;8;30", text)
        self.assertEqual(self.client.get(reverse("market_compare"), {"by": "hex"}).status_code, 200)

    def test_compare_keeps_at_most_five(self):
        self.fill()
        for name in "АБВГ":
            district_row(name)
        response = self.client.get(reverse("market_compare"), {"item": ["Центр", "Джал", "А", "Б", "В", "Г"]})
        self.assertEqual(len(response.context["chosen"]), 5)
        self.assertContains(response, "больше пяти")


class ScreenCalculationsTest(SimpleTestCase):
    def test_premium_on_small_set_with_known_answer(self):
        """Район А: разница 200 при весе 10; район Б: разница 100 при весе 30. (200*10 + 100*30) / 40 = 125."""
        rows = [("А", "euro", 1200.0)] * 5 + [("А", "pso", 1000.0)] * 5 + [("Б", "euro", 1100.0)] * 20 + [("Б", "pso", 1000.0)] * 10
        frame = pd.DataFrame(rows, columns=["district", "condition", "ppm2"])
        result = dash.premium(frame, "condition", "euro", "pso")
        self.assertAlmostEqual(result["value"], 125.0)
        self.assertEqual(result["districts"], 2)
        self.assertEqual(result["count"], 25)
        self.assertAlmostEqual(result["pct"], 12.5)

    def test_premium_skips_small_districts_and_needs_two(self):
        rows = [("А", "euro", 1200.0)] * 5 + [("А", "pso", 1000.0)] * 5 + [("Б", "euro", 9000.0)] * 4 + [("Б", "pso", 1000.0)] * 10
        frame = pd.DataFrame(rows, columns=["district", "condition", "ppm2"])
        self.assertIsNone(dash.premium(frame, "condition", "euro", "pso"))
        self.assertAlmostEqual(dash.premium(frame, "condition", "euro", "pso", min_districts=1)["value"], 200.0)

    def test_premium_without_base_compares_with_rest_of_district(self):
        rows = [("А", "Ария", 1200.0)] * 5 + [("А", "", 1000.0)] * 6
        frame = pd.DataFrame(rows, columns=["district", "complex", "ppm2"])
        self.assertAlmostEqual(dash.premium(frame, "complex", "Ария", min_districts=1)["value"], 200.0)

    def test_index_of_base_month_is_100(self):
        valid = [{"month": date(2026, m, 1), "median_ppm2": v, "count": 10} for m, v in ((1, 800.0), (2, 1000.0), (3, 1200.0))]
        index = dash.price_index(valid)
        self.assertEqual(index[0]["index"], 100)
        self.assertAlmostEqual(index[2]["index"], 150.0)
        moved = dash.price_index(valid, date(2026, 2, 1))
        self.assertEqual(moved[0]["index"], 100)
        self.assertAlmostEqual(moved[1]["index"], 120.0)
        self.assertEqual(dash.price_index([]), [])

    def test_lag_correlation_counts_months_and_needs_enough(self):
        months = [dash.shift_month(date(2024, 1, 1), i) for i in range(20)]
        housing = {m: float(i) for i, m in enumerate(months)}
        rho, n = dash.lag_correlation(housing, housing, 0)
        self.assertAlmostEqual(rho, 1.0)
        self.assertEqual(n, 20)
        self.assertEqual(dash.lag_correlation(housing, housing, 6)[1], 14)
        short = dict(list(housing.items())[:5])
        self.assertEqual(dash.lag_correlation(short, housing, 0), (None, 5))

    def test_table_formats_for_page_and_csv(self):
        table = dash.Table("t", "Т", [("Название", "text"), ("Цена", "price"), ("Доля", "pct")],
                           [["А", 1234.5, dash.FEW], ["Б", None, 12.0]])
        self.assertEqual(table.plain(), [["А", "1234,5", "мало данных"], ["Б", "", "12"]])
        self.assertEqual(table.twin[1], ["Б", "—", "12,0%"])


class CsvExportTest(ScreensCase):
    def test_every_screen_gives_russian_csv_with_bom(self):
        self.fill()
        for name in SCREENS:
            response = self.client.get(reverse(name), {"format": "csv"})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"), name)
            self.assertIn("text/csv", response["Content-Type"])

    def test_one_table_and_real_values(self):
        self.fill()
        response = self.client.get(reverse("market_districts"), {"format": "csv", "table": "districts"})
        text = response.content.decode("utf-8-sig")
        self.assertEqual(text.splitlines()[0].split(";")[:2], ["Район", "Объявлений"])
        self.assertIn("Центр;20;2000", text)
        self.assertIn("Тунгуч;4;мало данных", text)

    def test_reports_market_and_quality_have_csv(self):
        self.fill()
        quality.build_quality(DAY)
        for slug in ("market", "quality"):
            self.assertContains(self.client.get(reverse("report", args=[slug])), "Скачать CSV")
            response = self.client.get(reverse("report", args=[slug]), {"format": "csv"})
            self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"), slug)
            self.assertIn("text/csv", response["Content-Type"])


class QualityScreenTest(ScreensCase):
    def test_few_data_is_not_reported_as_no_drift(self):
        quality.build_quality(DAY)
        response = self.client.get(reverse("quality"))
        self.assertContains(response, "Дрейф пока не проверить")
        self.assertNotContains(response, "Сдвига распределений не найдено")
        self.assertNotContains(response, "<td>нет дрейфа</td>")
        self.assertContains(response, "мало данных")

    def test_drift_warns_that_model_may_be_stale(self):
        m = quality.compute(DAY)
        m["drift"]["sale"]["area"] = {"n_recent": 40, "n_base": 40, "statistic": 0.5, "pvalue": 0.0001, "drifted": True, "status": "дрейф"}
        m["drift_detected"] = True
        QualityDaily.objects.create(date=DAY, metrics=m)
        self.assertContains(self.client.get(reverse("quality")), "могла устареть")

    def test_reasons_are_ranked_with_share_and_meaning(self):
        for i, reason in enumerate(["no_address"] * 3 + ["no_house_number"] * 5):
            RejectedListing.objects.create(source="house", external_id=str(i), reason=reason, seen_on=DAY)
        quality.build_quality(DAY)
        response = self.client.get(reverse("quality"))
        rows = response.context["reasons"]["table"].rows
        self.assertEqual([r[0] for r in rows], ["Нет номера дома", "Нет адреса"])
        self.assertEqual(rows[0][1], 5)
        self.assertEqual(rows[0][2], 62.5)
        self.assertContains(response, "точку не с чем сверить")

    def test_approx_share_comes_from_quality_metrics(self):
        prop = listing(1)
        Property.objects.filter(pk=prop.pk).update(district_approx=True)
        listing(2)
        self.assertEqual(quality.build_quality(DAY)["district_approx_share"], 50.0)
        self.assertIn("50%", dash._approx_note())

    def test_airflow_error_does_not_break_page(self):
        quality.build_quality(DAY)
        cache.delete("airflow_status")
        self.addCleanup(cache.delete, "airflow_status")
        with override_settings(AIRFLOW_API_URL="http://airflow.invalid/api/v1"), \
                mock.patch("warehouse.dashboards.requests.get", side_effect=dash.requests.ConnectionError("нет")):
            response = self.client.get(reverse("quality"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "не ответил")

    def test_airflow_status_is_shown(self):
        cache.delete("airflow_status")
        self.addCleanup(cache.delete, "airflow_status")
        answer = mock.Mock()
        answer.json.return_value = {"dags": [{"dag_id": "ingest_listings", "is_paused": False}]}
        with override_settings(AIRFLOW_API_URL="http://airflow.invalid/api/v1"), \
                mock.patch("warehouse.dashboards.requests.get", return_value=answer):
            response = self.client.get(reverse("quality"))
        self.assertContains(response, "ingest_listings")

    def test_runs_table_shows_last_run_of_each_step(self):
        PipelineRun.objects.create(dag="clean_listings", task="clean", run_date=DAY, status="failed", message="сломалось")
        response = self.client.get(reverse("quality"))
        self.assertContains(response, "clean_listings")
        self.assertContains(response, "сломалось")


class QueueTest(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("staff", password="x", is_staff=True)
        self.earlier, self.later = listing(1), listing(2)
        self.pair = ReviewItem.objects.create(kind="duplicate", key="duplicate:a|b", property=self.later, other=self.earlier)
        normalize.reload_dictionaries()
        self.addCleanup(normalize.reload_dictionaries)

    def post(self, item, action, **extra):
        return self.client.post(reverse("queue"), {"item": item.pk, "action": action, **extra})

    def test_anonymous_and_ordinary_user_go_to_login(self):
        self.assertIn(reverse("login"), self.client.get(reverse("queue"))["Location"])
        self.assertEqual(self.post(self.pair, "confirm").status_code, 302)
        self.pair.refresh_from_db()
        self.assertEqual(self.pair.status, "open")
        self.client.force_login(get_user_model().objects.create_user("user", password="x"))
        self.assertIn(reverse("login"), self.client.get(reverse("queue"))["Location"])

    def test_page_shows_all_three_sections_for_staff(self):
        ReviewItem.objects.create(kind="district", key="district:x", payload={"raw": "Сары-Булак", "source": "house", "external_id": "9"})
        ReviewItem.objects.create(kind="address", key="address:house:9", payload={
            "address": "Токтогула 1", "card_lat": 42.87, "card_lng": 74.6, "geo_lat": 42.88, "geo_lng": 74.61,
            "distance_m": 1300.0, "detail": "Точка далеко"})
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(reverse("queue")), "Это дубликат")
        self.assertContains(self.client.get(reverse("queue"), {"kind": "district"}), "Сары-Булак")
        response = self.client.get(reverse("queue"), {"kind": "address"})
        self.assertContains(response, "Принять точку объявления")
        self.assertContains(response, dash.num(1300) + " м")

    def test_csrf_is_enforced(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(client.post(reverse("queue"), {"item": self.pair.pk, "action": "confirm"}).status_code, 403)

    def test_duplicate_confirm_links_and_saves_decision(self):
        self.client.force_login(self.staff)
        self.post(self.pair, "confirm")
        self.later.refresh_from_db()
        self.pair.refresh_from_db()
        self.assertEqual(self.later.duplicate_of_id, self.earlier.pk)
        self.assertEqual(self.pair.status, "confirmed")
        self.assertEqual(self.pair.decided_by, self.staff)
        self.assertIsNotNone(self.pair.decided_at)

    def test_duplicate_has_no_chains(self):
        origin = listing(10)
        Property.objects.filter(pk=self.earlier.pk).update(duplicate_of=origin)
        child = listing(11)
        Property.objects.filter(pk=child.pk).update(duplicate_of=self.later)
        self.client.force_login(self.staff)
        self.post(self.pair, "confirm")
        self.later.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(self.later.duplicate_of_id, origin.pk)
        self.assertEqual(child.duplicate_of_id, origin.pk)

    def test_duplicate_reject_keeps_objects_apart(self):
        self.client.force_login(self.staff)
        self.post(self.pair, "reject")
        self.later.refresh_from_db()
        self.pair.refresh_from_db()
        self.assertIsNone(self.later.duplicate_of_id)
        self.assertEqual(self.pair.status, "rejected")

    def test_decided_item_is_not_changed_again(self):
        self.client.force_login(self.staff)
        self.post(self.pair, "reject")
        self.post(self.pair, "confirm")
        self.pair.refresh_from_db()
        self.assertEqual(self.pair.status, "rejected")

    def test_address_confirm_follows_clean_day_contract(self):
        item = ReviewItem.objects.create(kind="address", key="address:house:5", payload={"source": "house", "external_id": "5"})
        self.client.force_login(self.staff)
        self.post(item, "confirm")
        item.refresh_from_db()
        self.assertEqual(item.status, "confirmed")
        self.assertEqual(item.decided_by, self.staff)
        self.assertEqual(Property.objects.filter(external_id="5").count(), 0)

    def test_decision_on_address_covers_all_its_listings(self):
        first = ReviewItem.objects.create(kind="address", key="address:house:7", payload={"address": "Токомбаева 21/6"})
        second = ReviewItem.objects.create(kind="address", key="address:house:8", payload={"address": "Токомбаева 21/6"})
        other = ReviewItem.objects.create(kind="address", key="address:house:9", payload={"address": "Манаса 48"})
        self.client.force_login(self.staff)
        response = self.client.get(reverse("queue"), {"kind": "address"})
        self.assertEqual(len(response.context["addresses"]), 2)
        self.assertContains(response, "На этом адресе объявлений: 2")
        self.post(first, "confirm")
        for item in (first, second, other):
            item.refresh_from_db()
        self.assertEqual((first.status, second.status, other.status), ("confirmed", "confirmed", "open"))
        self.assertEqual(second.decided_by, self.staff)

    def test_address_reject(self):
        item = ReviewItem.objects.create(kind="address", key="address:house:6", payload={})
        self.client.force_login(self.staff)
        self.post(item, "reject")
        item.refresh_from_db()
        self.assertEqual(item.status, "rejected")

    def test_district_alias_is_added_and_recognised(self):
        district = District.objects.create(name="Тестовый район", aliases=["тестовый"])
        prop = listing(20)
        Property.objects.filter(pk=prop.pk).update(external_id="77", district="")
        item = ReviewItem.objects.create(kind="district", key="district:сары", payload={"raw": "Сары-Булак", "source": "house", "external_id": "77"})
        self.client.force_login(self.staff)
        self.post(item, "confirm", district=district.pk)
        district.refresh_from_db()
        item.refresh_from_db()
        prop.refresh_from_db()
        self.assertIn("сары булак", district.aliases)
        self.assertEqual(item.status, "confirmed")
        self.assertEqual(prop.district, "Тестовый район")
        self.assertEqual(normalize.normalize_district("Сары-Булак"), "Тестовый район")

    def test_district_can_be_created_or_refused(self):
        item = ReviewItem.objects.create(kind="district", key="district:новый", payload={"raw": "Новый массив"})
        other = ReviewItem.objects.create(kind="district", key="district:ерунда", payload={"raw": "Церковь"})
        empty = ReviewItem.objects.create(kind="district", key="district:пусто", payload={"raw": "Что-то"})
        self.client.force_login(self.staff)
        self.post(item, "confirm", new_name="Новый массив")
        self.post(other, "reject")
        self.post(empty, "confirm")
        self.assertEqual(District.objects.get(name="Новый массив").aliases, ["новый массив"])
        other.refresh_from_db()
        empty.refresh_from_db()
        self.assertEqual(other.status, "rejected")
        self.assertEqual(empty.status, "open")

    def test_decisions_csv(self):
        self.client.force_login(self.staff)
        self.post(self.pair, "confirm")
        text = self.client.get(reverse("queue"), {"format": "csv"}).content.decode("utf-8-sig")
        self.assertIn("duplicate:a|b;Подтверждено;staff", text)


class ReportsTest(ScreensCase):
    def test_market_report_states_findings_with_numbers(self):
        self.fill()
        response = self.client.get(reverse("report", args=["market"]))
        joined = " ".join(response.context["sale"])
        self.assertIn("Самый дорогой район: Центр", joined)
        self.assertIn("Самый доступный: Джал", joined)
        self.assertIn("Районов с выборкой меньше 5 объявлений: 1", joined)
        self.assertNotIn("Тунгуч", joined)
        self.assertContains(response, "В каких пределах можно верить")

    def test_models_report_says_no_data_and_shows_metrics(self):
        self.assertContains(self.client.get(reverse("report", args=["models"])), "Модели ещё не обучались")
        ModelVersion.objects.create(kind="valuation", deal_type="sale", version="v1", algorithm="lightgbm", status="active",
                                    metrics={"lightgbm": {"mape": 13.5, "r2": 0.7}, "baseline": {"mape": 20.0}, "random_split": {"mape": 9.1}},
                                    importances=[["площадь", 10.0], ["район", 5.0]], notes="слабое место: мало домов")
        response = self.client.get(reverse("report", args=["models"]))
        self.assertContains(response, "lightgbm")
        self.assertContains(response, "13,5")
        self.assertContains(response, "Временное и случайное деление")
        self.assertContains(response, "слабое место")

    def test_models_report_shows_misunderstood_phrases(self):
        self.assertContains(self.client.get(reverse("report", args=["models"])), "в журнале чата пока нет реплик")
        for i, (text, understood) in enumerate((("кря", False), ("кря", False), ("двушка", True))):
            FactChatEvent.objects.create(session_id=str(i), date=DAY, intent="search", understood=understood, text=text)
        response = self.client.get(reverse("report", args=["models"]))
        self.assertContains(response, "кря")
        self.assertEqual(response.context["chat"]["missed"], 2)

    def test_limits_report_counts_real_values(self):
        listing(1)
        Property.objects.filter(pk=1).update(district_approx=True)
        response = self.client.get(reverse("report", args=["limits"]))
        self.assertContains(response, "Район определён приближённо у 1 из 1 (100%)")
        self.assertContains(response, "п. 12.3, 14.1")
        self.assertContains(response, "Модели ещё не обучены")

    def test_how_report_has_scheme_without_bench_then_with_it(self):
        response = self.client.get(reverse("report", args=["how"]))
        self.assertContains(response, "<svg")
        self.assertContains(response, "Замер скорости на этих данных ещё не проводился")
        self.assertContains(response, "Мы не называем выборку большими данными")
        (settings.DATA_DIR / "bench.json").write_text(json.dumps({"note": "синтетика", "results": [
            {"rows": 1000, "engine": "pandas", "seconds": 0.5, "groups": 10, "cores": 8, "date": "2026-11-02", "error": ""}]}), encoding="utf-8")
        response = self.client.get(reverse("report", args=["how"]))
        self.assertContains(response, "синтетика")
        self.assertNotContains(response, "Замер ещё не запускался")


class WarehouseApiTest(ScreensCase):
    def test_summary_shares_and_bad_deal(self):
        listing(1)
        listing(2)
        Property.objects.filter(pk=2).update(duplicate_of=1)
        Property.objects.filter(pk=1).update(geo_precision="exact")
        response = self.client.get("/api/analytics/summary/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual((data["count"], data["unique"]), (2, 1))
        self.assertEqual(data["duplicates_share"], 50.0)
        self.assertEqual(data["precision_share"]["exact"], 100.0)
        bad = self.client.get("/api/analytics/summary/", {"deal": "x"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["code"], "bad_deal")

    def test_districts_hides_small_samples(self):
        self.fill()
        rows = {r["district"]: r for r in self.client.get("/api/analytics/districts/").json()["results"]}
        self.assertEqual(rows["Центр"]["median_ppm2"], 2000.0)
        self.assertTrue(rows["Тунгуч"]["few"])
        self.assertIsNone(rows["Тунгуч"]["median_ppm2"])
        self.assertNotIn("Бишкек", rows)
        self.assertEqual(self.client.get("/api/analytics/districts/", {"rooms": "9"}).json()["code"], "bad_rooms")

    def test_materials_series_and_bad_period(self):
        external.ensure_materials()
        material = DimMaterial.objects.get(code="brick")
        for m in range(1, 4):
            FactMaterialPrice.objects.create(date=marts.dim_date(date(2026, m, 1)), material=material, price_kgs=10.0 * m, unit="шт")
        data = self.client.get("/api/analytics/materials/").json()
        self.assertEqual(data["series"]["brick"]["points"][0]["index"], 100)
        self.assertEqual(data["series"]["brick"]["points"][2]["index"], 300)
        self.assertEqual(len(data["correlations"][0]["lags"]), 7)
        self.assertEqual(self.client.get("/api/analytics/materials/", {"period": "abc"}).status_code, 400)

    def test_quality_by_date_and_errors(self):
        self.assertEqual(self.client.get("/api/quality/").json()["code"], "not_found")
        QualityDaily.objects.create(date=DAY, metrics={"date": DAY.isoformat()})
        self.assertEqual(self.client.get("/api/quality/").json()["date"], DAY.isoformat())
        self.assertEqual(self.client.get("/api/quality/", {"date": DAY.isoformat()}).status_code, 200)
        self.assertEqual(self.client.get("/api/quality/", {"date": "2020-01-01"}).status_code, 404)
        self.assertEqual(self.client.get("/api/quality/", {"date": "вчера"}).json()["code"], "bad_date")
