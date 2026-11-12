import math
import random
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone as tz
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from config.testing import StaffClient
from realty import geo
from realty.models import Property
from warehouse.models import FactForecast, FactMonthlyPrice, PipelineRun

from . import forecasting, registry, valuation
from .models import ModelVersion
from .views import quality_text

DAY = date(2026, 11, 2)
CITY = "Бишкек"
QUICK_FOREST = dict(n_estimators=15, min_samples_leaf=2, max_features=0.5, n_jobs=1, random_state=42)


def listing(i, deal="sale", days_ago=0, ppm2=None, **extra):
    rng = random.Random(i)
    lat, lng = 42.84 + rng.random() * 0.06, 74.56 + rng.random() * 0.08
    area = extra.pop("area", 40 + rng.random() * 80)
    condition = extra.pop("condition", rng.choice(["euro", "good", "average"]))
    dist = math.hypot((lat - 42.8766) * 111, (lng - 74.6038) * 82)
    if ppm2 is None:
        level = {"euro": 1.2, "good": 1.05, "average": 0.95}[condition] * (1 - 0.04 * dist)
        ppm2 = (1600 if deal == "sale" else 14) * level * (1 + (rng.random() - 0.5) * 0.08)
    fields = dict(source="house", external_id=f"{deal}{i}", deal_type=deal, property_type="apartment", condition=condition,
                  material=rng.choice(["brick", "monolith"]), price_usd=ppm2 * area, area=area, price_per_m2=ppm2, rooms=rng.randint(1, 4),
                  floor=rng.randint(1, 9), floors_total=9, lat=lat, lng=lng, geo_precision="exact", district=rng.choice(["Центр", "Джал"]),
                  published_at=datetime(2026, 11, 2, 12, tzinfo=tz.utc) - timedelta(days=days_ago), **geo.hex_cells(lat, lng))
    fields.update(extra)
    return Property(**fields)


def fill(n=160, deal="sale", span=200):
    Property.objects.bulk_create([listing(i, deal, days_ago=span * i / n) for i in range(n)])


def months_back(n, last="2026-10"):
    return [p.to_timestamp().date() for p in pd.period_range(end=last, periods=n, freq="M")]


def series(scope, key, values, deal="sale", basis="snapshot", count=50, last="2026-10"):
    counts = count if isinstance(count, list) else [count] * len(values)
    FactMonthlyPrice.objects.bulk_create([
        FactMonthlyPrice(scope=scope, key=key, deal_type=deal, property_type="all", month=m, count=c, median_ppm2=v, p25=v, p75=v, basis=basis)
        for m, v, c in zip(months_back(len(values), last), values, counts)])


def trend(n, start=1000.0, step=12.0, seed=1):
    rng = random.Random(seed)
    return [start + step * i + rng.random() for i in range(n)]


class Quick(TestCase):
    """Обучение на маленьком наборе: файлы в своей папке, MLflow выключен, деревьев мало."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls._settings = override_settings(MODELS_DIR=Path(cls._tmp.name), MLFLOW_TRACKING_URI="")
        cls._settings.enable()
        cls._patches = [mock.patch.object(valuation, "FOREST", QUICK_FOREST), mock.patch.object(valuation, "MAX_ROUNDS", 70)]
        for p in cls._patches:
            p.start()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        for p in cls._patches:
            p.stop()
        cls._settings.disable()
        cls._tmp.cleanup()

    def setUp(self):
        cache.clear()


class SplitAndFeaturesTest(Quick):
    def test_time_split_has_no_future_in_training(self):
        fill(160, span=100)
        train, test, window = valuation.time_split(valuation.load("sale", DAY))
        self.assertEqual(window, 28)
        self.assertLess(train.published.max(), test.published.min())
        self.assertEqual(len(train) + len(test), 160)

    def test_window_grows_when_last_weeks_are_thin(self):
        Property.objects.bulk_create([listing(i, days_ago=40 + i) for i in range(80)])
        _, test, window = valuation.time_split(valuation.load("sale", DAY))
        self.assertGreater(window, 28)
        self.assertGreaterEqual(len(test), valuation.MIN_TEST)

    def test_features_do_not_contain_price(self):
        self.assertFalse(set(valuation.NUMERIC + valuation.CATEGORICAL + valuation.MACRO + valuation.MATERIALS) & valuation.FORBIDDEN)

    def test_own_price_does_not_reach_own_features(self):
        fill(120)
        df = valuation.load("sale", DAY)
        columns = valuation.NUMERIC + valuation.CATEGORICAL
        before = valuation.features(df, valuation._spec(df, columns, DAY)).iloc[0]
        changed = df.copy()
        changed.loc[0, "price_per_m2"] = 99999.0
        after = valuation.features(changed, valuation._spec(changed, columns, DAY)).iloc[0]
        pd.testing.assert_series_equal(before.astype(str), after.astype(str))

    def test_test_rows_do_not_change_training_tables(self):
        fill(160)
        train, test, _ = valuation.time_split(valuation.load("sale", DAY))
        columns = valuation.NUMERIC + valuation.CATEGORICAL
        spec = valuation._spec(train, columns, DAY)
        self.assertEqual(sum(len(v) for v in spec["cells"].values()), len(train))

    def test_baseline_uses_median_of_district_type_rooms_with_fallback(self):
        rows = [listing(i, ppm2=p, rooms=2, district="Центр") for i, p in enumerate([1000, 1200, 1400])]
        rows += [listing(10 + i, ppm2=p, rooms=3, district="Джал") for i, p in enumerate([500, 700, 900, 1100])]
        Property.objects.bulk_create(rows)
        df = valuation.load("sale", DAY)
        model = valuation.baseline_fit(df)
        probe = df.iloc[[0, 3]].copy()
        self.assertEqual(list(valuation.baseline_predict(model, probe)), [1200.0, 800.0])
        probe = df.iloc[[0]].assign(district="Незнакомый", rooms=7)
        self.assertEqual(valuation.baseline_predict(model, probe)[0], 1000.0)  # только тип: медиана всех семи

    def test_scores(self):
        result = valuation.scores([100, 200], [110, 180], low=[90, 205], high=[120, 210])
        self.assertAlmostEqual(result["mae"], 15)
        self.assertAlmostEqual(result["mape"], 10)
        self.assertEqual(result["coverage"], 50)


class TrainingTest(Quick):
    @classmethod
    def setUpTestData(cls):
        fill(170)
        cls.row = valuation.train_deal("sale", DAY)

    def test_version_compared_with_baseline_and_random_split(self):
        metrics = self.row.metrics
        self.assertEqual(self.row.status, "active")
        self.assertEqual(set(metrics["algorithms"]), {"baseline", "random_forest", "gradient_boosting", "lightgbm"})
        self.assertEqual(set(metrics["random_split"]), {"baseline", "random_forest", "gradient_boosting", "lightgbm"})
        self.assertIn("coverage", metrics["algorithms"]["lightgbm"])
        self.assertIn("MAPE", metrics["split_note"])
        self.assertTrue(self.row.importances)
        self.assertTrue(Path(self.row.artifact).exists())

    def test_sanity_area_and_center(self):
        check = self.row.metrics["sanity"]
        self.assertGreaterEqual(check["area_share"], 90)
        self.assertEqual(check["center_share"], 100)  # монотонное ограничение по расстоянию до центра

    def test_external_series_off_without_data(self):
        self.assertFalse(self.row.metrics["external"]["macro"]["on"])
        self.assertIn("рядов нет", self.row.metrics["external"]["materials"]["reason"])

    def test_training_is_idempotent(self):
        before = ModelVersion.objects.count()
        again = valuation.train_deal("sale", DAY)
        self.assertEqual(again.version, self.row.version)
        self.assertEqual(ModelVersion.objects.count(), before)
        self.assertEqual(again.status, "active")

    def test_score_all_writes_estimates_and_rebuilds_mart(self):
        with mock.patch.object(valuation.marts, "latest_date", return_value=DAY), mock.patch.object(valuation.marts, "build_day") as build, \
                mock.patch.object(valuation.maps, "invalidate") as invalidate:
            scored = valuation.score_all()
        self.assertEqual(scored, 170)
        build.assert_called_once_with(DAY)
        invalidate.assert_called_once()
        item = Property.objects.exclude(est_version="").first()
        self.assertEqual(item.est_version, self.row.version)
        self.assertLessEqual(item.est_low, item.est_ppm2)
        self.assertGreaterEqual(item.est_high, item.est_ppm2)
        self.assertAlmostEqual(item.est_diff_pct, (item.price_per_m2 - item.est_ppm2) / item.est_ppm2 * 100, places=1)

    def test_inactive_listing_is_not_scored(self):
        Property.objects.filter(pk=Property.objects.first().pk).update(is_active=False)
        with mock.patch.object(valuation.marts, "latest_date", return_value=None):
            self.assertEqual(valuation.score_all(), 169)

    def test_predict_one(self):
        result = valuation.predict_one({"deal": "sale", "ptype": "apartment", "lat": 42.87, "lng": 74.6, "area": 60, "rooms": 2, "floor": 3,
                                        "floors_total": 9, "condition": "euro", "material": "brick", "price": 100000})
        self.assertAlmostEqual(result["total"], result["ppm2"] * 60)
        self.assertLessEqual(result["low"], result["ppm2"])
        self.assertTrue(result["contributions"])
        self.assertAlmostEqual(result["diff_pct"], (100000 - result["total"]) / result["total"] * 100)

    def test_no_rent_model_is_a_clear_error(self):
        with self.assertRaises(valuation.ValuationError) as caught:
            valuation.predict_one({"deal": "rent", "lat": 42.87, "lng": 74.6, "area": 60})
        self.assertEqual(caught.exception.code, "no_model")

    def test_too_few_rows_are_not_trained_and_reason_is_saved(self):
        row = valuation.train_deal("rent", DAY)
        self.assertEqual(row.status, "rejected")
        self.assertIn("нужно не меньше 60", row.notes)
        self.assertFalse(row.artifact)


class RegistryTest(Quick):
    def test_decide(self):
        self.assertEqual(registry.decide(10.0, 15.0, None)[0], "active")
        self.assertEqual(registry.decide(10.1, 15.0, 10.0)[0], "active")  # хуже меньше чем на 2%
        self.assertEqual(registry.decide(10.3, 15.0, 10.0)[0], "rejected")  # хуже больше чем на 2%
        self.assertEqual(registry.decide(16.0, 15.0, None)[0], "rejected")  # хуже базовой
        self.assertEqual(registry.decide(None, 15.0, None)[0], "rejected")

    def test_worse_version_does_not_replace_active(self):
        good = registry.save("valuation", "sale", "A-good", "lightgbm", error=10.0, baseline=20.0)
        worse = registry.save("valuation", "sale", "A-worse", "lightgbm", error=11.0, baseline=20.0)
        good.refresh_from_db()
        self.assertEqual((good.status, worse.status), ("active", "rejected"))
        self.assertIn("более чем на 2%", worse.notes)
        better = registry.save("valuation", "sale", "A-better", "lightgbm", error=9.0, baseline=20.0)
        good.refresh_from_db()
        self.assertEqual((better.status, good.status), ("active", "candidate"))

    def test_mlflow_failure_does_not_break_training(self):
        with override_settings(MLFLOW_TRACKING_URI="file:///nowhere"), mock.patch.dict(sys.modules, {"mlflow": None}):
            row = registry.save("valuation", "sale", "A-x", "lightgbm", error=1.0, baseline=2.0, artifact={"a": 1})
        self.assertEqual(row.status, "active")
        self.assertIn("MLflow недоступен", row.notes)

    def test_metric_names_are_flat_numbers(self):
        flat = registry._numbers({"levels": {"city": {"h3": {"seasonal_naive": {"smape": 1.5, "coverage_n": 3, "name": "x"}}}}, "ok": True})
        self.assertEqual(flat, {"city.h3.snaive.smape": 1.5})

    def test_background_work_records_status(self):
        run = PipelineRun.objects.create(dag="manual_train", task="forecast", run_date=DAY)
        with mock.patch.object(registry, "call_command") as command:
            registry._work(run.pk, "forecast")
        command.assert_called_once_with("forecast")
        run.refresh_from_db()
        self.assertEqual(run.status, "success")
        self.assertIsNone(registry.running())
        run = PipelineRun.objects.create(dag="manual_train", task="forecast", run_date=DAY)
        self.assertEqual(registry.running().pk, run.pk)
        with mock.patch.object(registry, "call_command", side_effect=ValueError("сбой")):
            registry._work(run.pk, "forecast")
        run.refresh_from_db()
        self.assertEqual((run.status, run.message), ("failed", "сбой"))
        self.assertIsNone(registry.running())


def only_ets(scope, n, has_exog):
    return ["naive", "ets"] if n >= forecasting.MIN_TRAIN else ["naive"]


class ForecastRulesTest(Quick):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(forecasting, "MIN_GLOBAL", 10 ** 6)  # LightGBM по лагам проверяется отдельным тестом
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_sale(self):
        with mock.patch.object(forecasting, "available", only_ets):
            return forecasting.run_deal("sale", DAY)

    def test_month_with_few_listings_is_not_an_observation(self):
        series("city", CITY, [100.0, 110.0, 120.0], count=[50, 3, 50])
        frame = forecasting.load_series("sale", "snapshot")[("city", CITY)]
        self.assertTrue(np.isnan(frame.y.iloc[1]))
        self.assertEqual(frame.y.notna().sum(), 2)

    def test_seasonality_needs_18_months(self):
        self.assertNotIn("seasonal_naive", forecasting.available("city", 17, False))
        self.assertIn("seasonal_naive", forecasting.available("city", 18, False))
        self.assertNotIn("sarimax_x", forecasting.available("city", 24, False))
        self.assertIn("sarimax_x", forecasting.available("city", 24, True))
        self.assertNotIn("sarimax", forecasting.available("district", 24, True))

    def test_seasonal_naive_takes_the_same_month_last_year(self):
        train = pd.Series(np.arange(1.0, 25.0))
        self.assertEqual(list(forecasting._seasonal_naive(train, 3)), [13.0, 14.0, 15.0])

    def test_basis_is_snapshot_only_with_12_months(self):
        series("city", CITY, trend(11))
        self.assertEqual(forecasting.basis_for("sale"), "published")
        FactMonthlyPrice.objects.all().delete()
        series("city", CITY, trend(12))
        self.assertEqual(forecasting.basis_for("sale"), "snapshot")

    def test_short_history_city_and_districts_only_up_to_3_months(self):
        series("city", CITY, trend(9), basis="published")
        series("district", "Центр", trend(9, 1200), basis="published")
        series("hex", "882a100d2bfffff", trend(9, 1300), basis="published", count=30)
        result = self.run_sale()
        rows = FactForecast.objects.all()
        self.assertEqual(result["basis"], "published")
        self.assertEqual({r.scope for r in rows}, {"city", "district"})
        self.assertEqual({r.horizon for r in rows}, {1, 3})
        self.assertEqual({r.quality for r in rows}, {"preliminary"})
        self.assertEqual({r.algorithm for r in rows}, {"naive"})  # точек проверки мало: модель не публикуется
        version = ModelVersion.objects.get(kind="forecast")
        self.assertEqual(version.status, "rejected")
        self.assertIn("точек", version.notes)
        city = rows.get(scope="city", horizon=3)
        self.assertGreater((city.ppm2_high - city.ppm2_low) / city.ppm2_pred, 0.2)  # широкий интервал

    def test_too_little_history_gives_no_forecast_and_a_reason(self):
        series("city", CITY, trend(4), basis="published")
        result = self.run_sale()
        self.assertEqual(result["rows"], 0)
        self.assertFalse(FactForecast.objects.exists())
        self.assertIn("слишком мало", ModelVersion.objects.get(kind="forecast").notes)

    def test_published_series_drops_first_days_of_month(self):
        series("city", CITY, trend(10), basis="published", last="2026-11")
        with mock.patch.object(forecasting.marts, "latest_date", return_value=DAY):
            frame = forecasting.load_series("sale", "published")[("city", CITY)]
        self.assertEqual(str(frame.index[-1]), "2026-10")

    def test_model_better_than_naive_is_published(self):
        series("city", CITY, trend(24))
        series("district", "Центр", trend(24, 1400, seed=2))
        result = self.run_sale()
        city = FactForecast.objects.filter(scope="city")
        self.assertEqual({r.quality for r in city}, {"beats_naive"})
        self.assertEqual({r.algorithm for r in city}, {"ets"})
        self.assertEqual({r.horizon for r in city}, {1, 3, 6})
        self.assertGreater(result["gain"], 0)
        version = ModelVersion.objects.get(kind="forecast")
        self.assertEqual(version.status, "active")
        self.assertIn("Лучше наивного", quality_text(city.first(), version, "city", CITY))
        for r in city:
            self.assertLess(r.ppm2_low, r.ppm2_pred)
            self.assertGreater(r.ppm2_high, r.ppm2_pred)

    def test_model_worse_than_naive_is_not_published(self):
        series("city", CITY, trend(24, step=0.0))
        bad = lambda train, steps, exog=None: np.repeat(float(train.iloc[-1]) * 1.5, steps)
        with mock.patch.dict(forecasting.FORECASTERS, {"ets": bad}):
            self.run_sale()
        rows = FactForecast.objects.filter(scope="city")
        self.assertEqual({r.algorithm for r in rows}, {"naive"})
        self.assertEqual({r.quality for r in rows}, {"naive_only"})
        version = ModelVersion.objects.get(kind="forecast")
        self.assertEqual(version.status, "rejected")
        self.assertIn("не обошёл", version.notes)
        self.assertIn("Только наивный", quality_text(rows.first(), version, "city", CITY))

    def test_forecast_is_idempotent(self):
        series("city", CITY, trend(24))
        self.run_sale()
        first = list(FactForecast.objects.order_by("horizon").values_list("horizon", "ppm2_pred", "ppm2_low", "model_version"))
        versions = ModelVersion.objects.count()
        self.run_sale()
        self.assertEqual(list(FactForecast.objects.order_by("horizon").values_list("horizon", "ppm2_pred", "ppm2_low", "model_version")), first)
        self.assertEqual(ModelVersion.objects.count(), versions)

    def test_worse_version_keeps_previous_forecast(self):
        series("city", CITY, trend(24))
        ModelVersion.objects.create(kind="forecast", deal_type="sale", version="B-old", algorithm="ets", status="active", metrics={"error": 0.0001})
        FactForecast.objects.create(scope="city", key=CITY, deal_type="sale", target_month=date(2026, 11, 1), horizon=1, ppm2_pred=1, ppm2_low=1,
                                    ppm2_high=1, model_version="B-old", algorithm="ets", quality="beats_naive", created_on=date(2026, 10, 1))
        result = self.run_sale()
        self.assertTrue(result["kept_previous"])
        self.assertEqual(ModelVersion.objects.get(version="B-old").status, "active")
        self.assertEqual(FactForecast.objects.get().model_version, "B-old")

    def test_sparse_hex_uses_district_with_stable_gap(self):
        dense, sparse = "882a100d2bfffff", "882a100d2dfffff"
        series("city", CITY, trend(24))
        values = trend(24, 1200, seed=3)
        series("district", "Центр", values)
        series("hex", dense, trend(24, 1300, seed=4), count=25)
        series("hex", sparse, [v * 1.25 for v in values], count=6)
        Property.objects.bulk_create([listing(1, hex_r8=sparse, district="Центр"), listing(2, hex_r8=dense, district="Центр")])
        self.run_sale()
        by_district = FactForecast.objects.filter(scope="hex", key=sparse)
        self.assertEqual({r.quality for r in by_district}, {"by_district"})
        self.assertEqual({r.algorithm for r in by_district}, {"district_gap"})
        for r in by_district:
            base = FactForecast.objects.get(scope="district", key="Центр", horizon=r.horizon)
            self.assertAlmostEqual(r.ppm2_pred, base.ppm2_pred * 1.25, delta=0.1)
        self.assertNotEqual(FactForecast.objects.filter(scope="hex", key=dense).first().quality, "by_district")
        self.assertEqual(ModelVersion.objects.get(kind="forecast").params["hex_own"], 1)
        self.assertIn("Прогноз по району", quality_text(by_district.first(), None, "hex", sparse))

    def test_own_hex_needs_10_listings_a_month(self):
        index = pd.period_range("2025-01", periods=14, freq="M")
        self.assertTrue(forecasting.own_hex(pd.DataFrame({"count": [12] * 14}, index=index)))
        self.assertFalse(forecasting.own_hex(pd.DataFrame({"count": [9] * 14}, index=index)))
        self.assertFalse(forecasting.own_hex(pd.DataFrame({"count": [12] * 13 + [2]}, index=index)))

    def test_backtest_never_sees_the_future(self):
        seen = []

        def spy(train, steps, exog=None):
            seen.append(train.index[-1])
            return np.repeat(float(train.iloc[-1]), steps)

        frame = pd.DataFrame({"y": trend(20), "count": [50] * 20}, index=pd.period_range("2025-01", periods=20, freq="M"))
        with mock.patch.dict(forecasting.FORECASTERS, {"naive": spy}), mock.patch.object(forecasting, "available", lambda *a: ["naive"]):
            rows = forecasting.backtest({("city", CITY): frame}, pd.DataFrame())
        self.assertEqual(len(seen), forecasting.ORIGINS)
        self.assertTrue((rows.target >= rows.origin).all())
        self.assertEqual(max(seen), frame.index[-2])
        one = rows[rows.h == 3].iloc[0]
        self.assertAlmostEqual(one.pred, frame.y[one.origin - 1])

    def test_global_lags_learn_only_from_the_past(self):
        frame = pd.DataFrame({"y": trend(30), "count": [50] * 30}, index=pd.period_range("2024-01", periods=30, freq="M"))
        table = forecasting._lag_table({("city", CITY): frame})
        with mock.patch.object(forecasting, "MIN_GLOBAL", 5), mock.patch("lightgbm.train") as train:
            forecasting._global_models(table, frame.index[20])
        used = train.call_args_list[1].args[1].data  # горизонт 3
        self.assertEqual(len(used), 20 - 3)

    def test_coverage_does_not_use_later_errors(self):
        origins = pd.period_range("2026-01", periods=6, freq="M")
        part = pd.DataFrame({"origin": origins, "target": origins, "y": [100.0] * 6, "pred": [100.0] * 5 + [50.0]})
        coverage, checked = forecasting._coverage(part)
        self.assertEqual(checked, 3)  # первые три точки только копят ошибки
        self.assertAlmostEqual(coverage, 200 / 3)

    def test_choose_needs_three_points(self):
        rows = pd.DataFrame([dict(scope="city", key=CITY, algo=a, h=3, origin=o, target=o, y=100.0, pred=p, scale=1.0)
                             for o in range(2) for a, p in (("naive", 110.0), ("ets", 101.0))])
        self.assertIsNone(forecasting.choose(rows, "city")[0])
        rows = pd.DataFrame([dict(scope="city", key=CITY, algo=a, h=3, origin=o, target=o, y=100.0, pred=p, scale=1.0)
                             for o in range(4) for a, p in (("naive", 110.0), ("ets", 101.0))])
        self.assertEqual(forecasting.choose(rows, "city")[0], "ets")


class PagesTest(Quick):
    client_class = StaffClient  # прогноз и стройка — раздел Pro, модели — администратора

    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user("boss", password="x", is_staff=True)
        cls.plain = User.objects.create_user("plain", password="x")

    def form(self, **extra):
        return {"deal": "sale", "ptype": "apartment", "area": 60, "rooms": 2, "floor": 3, "floors_total": 9, "condition": "euro",
                "material": "brick", "lat": 42.87, "lng": 74.6, **extra}

    def test_pages_on_empty_base(self):
        self.assertEqual(self.client.get("/estimate/").status_code, 200)
        page = self.client.get("/forecast/")
        self.assertContains(page, "Прогноз для этого места ещё не рассчитан")
        self.assertContains(self.client.get("/models/"), "Модели ещё не обучались")
        self.assertContains(self.client.post("/estimate/", self.form()), "Рабочей модели для этой сделки нет")

    def test_form_rejects_point_outside_city(self):
        page = self.client.post("/estimate/", self.form(lat=10, lng=10))
        self.assertContains(page, "Точка вне Бишкека")

    def test_estimate_answers_on_same_page(self):
        fill(170)
        valuation.train_deal("sale", DAY)
        page = self.client.post("/estimate/", self.form(price=90000))
        self.assertContains(page, "Оценка модели, не гарантия цены")
        self.assertContains(page, "Интервал 80%")
        self.assertContains(page, "Вклад в оценку")
        self.assertContains(page, "<svg")
        self.assertContains(page, "мало данных")  # витрины соты в тесте нет

    def test_models_page_shows_comparison_and_button_only_to_admin(self):
        fill(170)
        valuation.train_deal("sale", DAY)
        self.client.logout()
        self.assertIn("/accounts/login/", self.client.get("/models/")["Location"])  # раздел администратора
        self.client.force_login(self.plain)
        self.assertIn("/accounts/login/", self.client.get("/models/")["Location"])
        self.client.force_login(self.staff)
        page = self.client.get("/models/")
        self.assertContains(page, "Базовая против алгоритмов")
        self.assertContains(page, "Деление по времени и случайное")
        self.assertContains(page, "Переобучить")

    def test_retrain_post_only_for_admin_and_runs_in_background(self):
        with mock.patch.object(registry, "start_training") as start:
            self.client.logout()
            self.assertIn("/accounts/login/", self.client.post("/models/")["Location"])
            self.client.force_login(self.plain)
            self.assertIn("/accounts/login/", self.client.post("/models/")["Location"])
            start.assert_not_called()
            self.client.force_login(self.staff)
            self.assertEqual(self.client.post("/models/").status_code, 302)
            start.assert_called_once_with("all")

    def test_retrain_post_is_csrf_protected(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(client.post("/models/").status_code, 403)

    def test_second_retrain_is_not_started_while_running(self):
        PipelineRun.objects.create(dag="manual_train", task="all", run_date=DAY)
        self.client.force_login(self.staff)
        with mock.patch.object(registry, "start_training") as start:
            self.client.post("/models/")
        start.assert_not_called()

    def test_forecast_page_with_data(self):
        series("city", CITY, trend(24))
        with mock.patch.object(forecasting, "available", only_ets), mock.patch.object(forecasting, "MIN_GLOBAL", 10 ** 6):
            forecasting.run_deal("sale", DAY)
        page = self.client.get("/forecast/")
        self.assertContains(page, "Качество:")
        self.assertContains(page, "Лучше наивного прогноза")
        self.assertContains(page, "Какие алгоритмы проверялись")
        self.assertContains(page, "не гарантия цены")
        self.assertContains(self.client.get("/forecast/?deal=sale&place=district:Нет"), "Прогноза для этой ячейки нет")

    def test_forecast_page_explains_short_history(self):
        series("city", CITY, trend(3), basis="published")
        with mock.patch.object(forecasting, "MIN_GLOBAL", 10 ** 6):
            forecasting.run_deal("sale", DAY)
        page = self.client.get("/forecast/")
        self.assertContains(page, "Прогноза для этой ячейки нет")
        self.assertContains(page, "нужно не меньше 6")
        self.assertContains(page, "Предварительно")

    def test_commands_write_journal(self):
        series("city", CITY, trend(3), basis="published")
        call_command("forecast", "--date=2026-11-02", verbosity=0, stdout=mock.Mock())
        call_command("train_models", "--date=2026-11-02", verbosity=0, stdout=mock.Mock())
        self.assertEqual(PipelineRun.objects.get(task="forecast").status, "success")
        self.assertEqual(PipelineRun.objects.get(task="train_models").status, "success")


class ApiTest(Quick):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user("boss", password="x", is_staff=True)
        cls.body = {"deal": "sale", "ptype": "apartment", "area": 60, "lat": 42.87, "lng": 74.6, "rooms": 2}

    def assertError(self, response, status, code):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.json()["code"], code)
        self.assertTrue(response.json()["message"])

    def test_predict_errors(self):
        self.assertError(self.client.post("/api/predict/", {"deal": "sale"}, content_type="application/json"), 400, "bad_request")
        self.assertError(self.client.post("/api/predict/", self.body, content_type="application/json"), 409, "no_model")

    def test_predict_is_csrf_protected_for_anonymous(self):
        response = Client(enforce_csrf_checks=True).post("/api/predict/", self.body, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertIn("CSRF", response.json()["message"])

    def test_predict_answer(self):
        fill(170)
        valuation.train_deal("sale", DAY)
        data = self.client.post("/api/predict/", {**self.body, "price": 90000}, content_type="application/json").json()
        self.assertGreater(data["ppm2"], 0)
        self.assertEqual(data["interval"]["level"], 80)
        self.assertTrue(data["contributions"])
        self.assertIsNotNone(data["deviation_pct"])
        self.assertEqual(data["note"], "оценка модели, не гарантия цены")

    def test_forecast_errors(self):
        self.assertError(self.client.get("/api/forecast/?scope=planet"), 400, "bad_scope")
        self.assertError(self.client.get("/api/forecast/?scope=district"), 400, "no_id")
        self.assertError(self.client.get("/api/forecast/?horizon=2"), 400, "bad_horizon")
        self.assertError(self.client.get("/api/forecast/?deal=swap"), 400, "bad_deal")
        self.assertError(self.client.get("/api/forecast/?scope=district&id=Нет"), 404, "not_found")

    def test_forecast_answer_and_horizon(self):
        series("city", CITY, trend(24))
        with mock.patch.object(forecasting, "available", only_ets), mock.patch.object(forecasting, "MIN_GLOBAL", 10 ** 6):
            forecasting.run_deal("sale", DAY)
        data = self.client.get("/api/forecast/").json()
        self.assertEqual([f["horizon"] for f in data["forecast"]], [1, 3, 6])
        self.assertEqual(len(data["fact"]), 24)
        self.assertEqual(data["quality"], "beats_naive")
        self.assertTrue(data["version"])
        self.assertEqual([f["horizon"] for f in self.client.get("/api/forecast/?horizon=3").json()["forecast"]], [3])

    def test_models_list(self):
        registry.save("valuation", "sale", "A-x", "lightgbm", error=1.0, baseline=2.0)
        data = self.client.get("/api/models/").json()
        self.assertEqual(data[0]["version"], "A-x")
        self.assertEqual(data[0]["metrics"]["error"], 1.0)

    def test_train_only_for_admin(self):
        post = lambda: self.client.post("/api/admin/train/", {"model": "forecast"}, content_type="application/json")
        self.assertEqual(post().status_code, 403)
        self.client.force_login(User.objects.create_user("plain", password="x"))
        self.assertEqual(post().status_code, 403)

    def test_train_starts_and_reports_run_id(self):
        self.client.force_login(self.staff)
        post = lambda model: self.client.post("/api/admin/train/", {"model": model}, content_type="application/json")
        self.assertError(post("weather"), 400, "bad_model")
        run = PipelineRun(pk=7, status="running")
        with mock.patch.object(registry, "start_training", return_value=run) as start:
            response = post("forecast")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["run_id"], 7)
        start.assert_called_once_with("forecast")
        PipelineRun.objects.create(dag="manual_train", task="all", run_date=DAY)
        self.assertError(post("forecast"), 409, "already_running")


class BuildCostTest(TestCase):
    client_class = StaffClient

    """Стоимость строительства: объёмы по размеру дома, цены с источником, пустая цена не выдумывается."""

    def test_quantities_grow_with_area_and_differ_by_wall(self):
        from pricing import construction
        small, _ = construction.quantities(100, 1, "brick")
        big, _ = construction.quantities(200, 1, "brick")
        self.assertGreater(big["brick"], small["brick"])
        self.assertAlmostEqual(big["concrete_slab"] / small["concrete_slab"], 2, places=5)
        blocks, _ = construction.quantities(100, 1, "block")
        self.assertIn("block", blocks)
        self.assertNotIn("brick", blocks)

    def test_missing_price_is_listed_not_invented(self):
        from pricing import construction
        est = construction.estimate(120, 2, "brick")
        self.assertIn("Арматура", est["missing"])
        self.assertNotIn("rebar", [r["code"] for r in est["lines"]])
        self.assertTrue(all(r["source"] for r in est["lines"]))
        self.assertLess(est["low"], est["high"])
        self.assertEqual(len(est["not_given"]), len(construction.EXTRAS))

    def test_uploaded_material_price_wins_over_found_one(self):
        from pricing import construction
        from warehouse.marts import dim_date
        from warehouse.models import DimMaterial, FactMaterialPrice
        material = DimMaterial.objects.create(code="rebar", name="Арматура", unit="т")
        FactMaterialPrice.objects.create(date=dim_date(date(2026, 10, 1)), material=material, price_kgs=61000, unit="т",
                                         source="прайс базы")
        est = construction.estimate(120, 2, "brick")
        rebar = next(r for r in est["lines"] if r["code"] == "rebar")
        self.assertEqual((rebar["price_low"], rebar["source"], rebar["as_of"]), (61000, "прайс базы", "01.10.2026"))
        self.assertNotIn("Арматура", est["missing"])

    def test_extras_enter_the_total(self):
        from pricing import construction
        base = construction.estimate(120, 2, "brick")
        more = construction.estimate(120, 2, "brick", {"windows": 300000, "finishing": 1000000})
        self.assertAlmostEqual(more["low"] - base["low"], 1300000)
        self.assertNotIn("Окна и двери", more["not_given"])

    def test_page_and_comparison_with_ready_house(self):
        self.assertEqual(self.client.get(reverse("build")).status_code, 200)
        data = {"area": 120, "floors": 2, "wall": "brick", "condition": "good", "land": 2000000, "lat": 42.87, "lng": 74.6,
                "windows": 1, "roof_work": 1, "concrete_work": 1, "engineering": 1, "finishing": 1, "project": 1, "connection": 1}
        ready = {"total": 100000, "total_low": 80000, "total_high": 120000, "ppm2": 833, "version": "A-test"}
        with mock.patch("pricing.valuation.predict_one", return_value=ready) as predict:
            response = self.client.post(reverse("build"), data)
        self.assertEqual(predict.call_args.args[0]["ptype"], "house")
        self.assertContains(response, "Из чего складывается цена")
        self.assertContains(response, "Нацстатком")
        self.assertContains(response, "Арматура")  # цены нет — так и сказано
        self.assertIsNone(response.context["verdict"])  # пока не все цены известны, вывода «построить или купить» нет
