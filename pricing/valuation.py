"""Модель A: справедливая цена за м² объекта (раздел 10 ТЗ).

Цель — log цены за м². Продажа и аренда обучаются раздельно. Качество меряется на последних неделях
по дате публикации; случайное деление считается только для сравнения и не публикуется.
"""
import math
from datetime import date

import lightgbm as lgb
import numpy as np
import pandas as pd
from django.conf import settings
from django.utils import timezone
from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor

from config.charts import num
from realty import geo, maps
from realty.models import Property
from realty.selectors import clean_qs
from warehouse import marts
from warehouse.models import FactHexPriceDaily, FactMacro, FactMaterialPrice

from . import registry

MIN_ROWS = 60  # меньше строк сделки: модель не обучается
WINDOW_DAYS = 28
MIN_TEST = 30  # меньше строк в проверке: окно расширяется
MIN_COMPLEX = 10  # ЖК реже этого не становится своей категорией
TARGET_MAPE = 12.0
ALPHA = 0.10  # интервал 80%: квантили 10% и 90%
MATERIAL_LAG = 3  # материалы дают эффект с запозданием; сдвиг задан вручную и проверяется на отложенных данных

# Широта и долгота отдельными признаками запрещают проверку раздела 16: дерево режет город как угодно, и путь к центру
# может удешевить объект. Поэтому место задают расстояние до центра (монотонно), район и цены соседних сот; train_deal
# каждый раз пересчитывает вариант с широтой и долготой и записывает разницу.
LATLNG = ["lat", "lng"]
NUMERIC = ["dist_center", "neighbor_ppm2", "density", "area", "rooms", "floor", "is_first", "is_last",
           "floors_total", "year_built", "days_on_market", "price_drops"]
CATEGORICAL = ["district", "property_type", "condition", "material", "series", "complex_name"]
MACRO = ["usd_kgs", "policy_rate", "mortgage_rate"]
MATERIALS = ["mat_brick", "mat_concrete", "mat_rebar", "mat_cement", "mat_build_index"]
FORBIDDEN = {"price_usd", "price_per_m2", "price_original", "price_deviation", "est_ppm2", "est_low", "est_high",
             "est_diff_pct", "published", "published_at"}
LABELS = {"lat": "Широта", "lng": "Долгота", "dist_center": "Расстояние до центра", "neighbor_ppm2": "Цены в соседних сотах",
          "density": "Объявлений в соте", "area": "Площадь", "rooms": "Комнаты", "floor": "Этаж", "is_first": "Первый этаж",
          "is_last": "Последний этаж", "floors_total": "Этажность", "year_built": "Год постройки",
          "days_on_market": "Срок экспозиции", "price_drops": "Снижения цены", "district": "Район",
          "property_type": "Тип объекта", "condition": "Ремонт", "material": "Материал стен", "series": "Серия дома",
          "complex_name": "Жилой комплекс", "usd_kgs": "Курс доллара", "policy_rate": "Учётная ставка",
          "mortgage_rate": "Ставка ипотеки", "mat_brick": "Цена кирпича", "mat_concrete": "Цена бетона",
          "mat_rebar": "Цена арматуры", "mat_cement": "Цена цемента", "mat_build_index": "Индекс стройматериалов"}
FIELDS = ["id", "deal_type", "property_type", "area", "price_per_m2", "rooms", "floor", "floors_total", "condition",
          "material", "series", "complex_name", "year_built", "price_drops", "district", "lat", "lng", "hex_r8",
          "published_at", "first_seen_at"]
NONE, OTHER = "нет", "другой"
BOOST = dict(learning_rate=0.03, num_leaves=15, min_data_in_leaf=8, feature_fraction=0.8, bagging_fraction=0.8, bagging_freq=1,
             lambda_l2=1.0, cat_smooth=20, min_data_per_group=8, max_cat_to_onehot=4, verbosity=-1, seed=42, deterministic=True,
             force_row_wise=True, num_threads=4)
HUBER = 0.3  # в логарифме цены: ошибка больше 35% считается выбросом и не тянет дерево за собой
MONOTONE = {"dist_center": -1}  # раздел 16: ближе к центру при прочих равных не дешевле
MAX_ROUNDS = 800
SMALL_PART = 0.005
FOREST = dict(n_estimators=300, min_samples_leaf=2, max_features=0.5, n_jobs=-1, random_state=42)
# Градиентный бустинг из scikit-learn: тот же метод, что LightGBM, для сравнения по ТЗ.
SK_BOOSTING = dict(n_estimators=600, learning_rate=0.05, max_depth=4, min_samples_leaf=5, subsample=0.8, random_state=42)
_bundles = {}


class ValuationError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _frame(qs):
    df = pd.DataFrame(list(qs.values(*FIELDS)), columns=FIELDS)
    if df.empty:
        return df.assign(published=pd.Series(dtype="datetime64[ns]"))
    published = pd.to_datetime(df.published_at, utc=True).fillna(pd.to_datetime(df.first_seen_at, utc=True))
    return df.assign(published=published.dt.tz_localize(None))


def load(deal, day=None):
    """Обучающий набор: чистые объявления с точным адресом или улицей."""
    df = _frame(clean_qs().filter(deal_type=deal, geo_precision__in=("exact", "street"), lat__isnull=False, lng__isnull=False))
    if day:
        df = df[df.published < pd.Timestamp(day) + pd.Timedelta(days=1)]
    return df.sort_values(["published", "id"]).reset_index(drop=True)


def time_split(df):
    """Раздел 10, правило 1: обучение на ранних, проверка на последних неделях. Возвращает (обучение, проверка, окно в днях)."""
    last = df.published.max()
    days = WINDOW_DAYS
    while (df.published > last - pd.Timedelta(days=days)).sum() < MIN_TEST and days < 730:
        days += 14
    border = last - pd.Timedelta(days=days)
    return df[df.published <= border], df[df.published > border], days


def external_series():
    """Помесячные ряды макро и материалов. Значение месяца — последнее известное к этому месяцу."""
    frames = []
    macro = pd.DataFrame(list(FactMacro.objects.values("date__date", *MACRO)))
    if not macro.empty:
        macro["month"] = pd.to_datetime(macro.pop("date__date")).dt.to_period("M")
        frames.append(macro.groupby("month")[MACRO].last().astype(float))
    prices = pd.DataFrame(list(FactMaterialPrice.objects.values("date__date", "material__code", "price_kgs")))
    if not prices.empty:
        prices["month"] = pd.to_datetime(prices.pop("date__date")).dt.to_period("M")
        table = prices.pivot_table(index="month", columns="material__code", values="price_kgs", aggfunc="last")
        table.columns = [f"mat_{c}" for c in table.columns]
        table.index = table.index + MATERIAL_LAG
        frames.append(table)
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, axis=1).sort_index()


def _usable(table, columns):
    """Ряд годится как признак, если в нём полгода значений и они меняются."""
    present = [c for c in columns if c in table.columns]
    return [c for c in present if table[c].notna().sum() >= 6 and table[c].nunique() >= 3]


def _ring_median(cell, cells):
    """Медиана соседних сот без своей: собственная цена объявления в свой признак не попадает."""
    if not cell:
        return np.nan
    values = [cells[c] for c in geo.neighbors(cell) if c != cell and c in cells]
    return float(np.median(np.concatenate(values))) if values else np.nan


def _distance_km(lat, lng):
    center_lat, center_lng = settings.CITY_CENTER
    return np.hypot((lat - center_lat) * 111.32, (lng - center_lng) * 111.32 * math.cos(math.radians(center_lat)))


def _spec(train, columns, day, external=None):
    """Всё, что считается по обучающей части: цены по сотам, категории. Проверочные строки сюда не входят."""
    cells = {cell: part.to_numpy(dtype=float) for cell, part in train.groupby("hex_r8").price_per_m2 if cell}
    categories = {}
    for col in CATEGORICAL:
        values = train[col].fillna("").astype(object)
        if col == "complex_name":
            counts = values[values != ""].value_counts()
            categories[col] = sorted(counts[counts >= MIN_COMPLEX].index) + [NONE, OTHER]
        else:
            categories[col] = sorted(set(values[values != ""]) | {NONE})
    return {"cells": cells, "categories": categories, "columns": list(columns), "day": pd.Timestamp(day),
            "external": external if external is not None else pd.DataFrame()}


def features(df, spec):
    """Матрица признаков. Цены самого объекта здесь нет: соседние соты считаются без его соты и только по обучающей части."""
    out = pd.DataFrame(index=df.index)
    for col in ("lat", "lng", "area", "rooms", "floor", "floors_total", "year_built", "price_drops"):
        out[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    out["dist_center"] = _distance_km(out.lat, out.lng)
    cells = spec["cells"]
    rings = {cell: _ring_median(cell, cells) for cell in df.hex_r8.unique()}
    out["neighbor_ppm2"] = df.hex_r8.map(rings).astype(float)
    out["density"] = df.hex_r8.map(lambda c: len(cells.get(c, ()))).astype(float)
    out["is_first"] = (out.floor == 1).astype(float).where(out.floor.notna())
    out["is_last"] = (out.floor == out.floors_total).astype(float).where(out.floor.notna() & out.floors_total.notna())
    out["days_on_market"] = (spec["day"] - df.published).dt.days.clip(lower=0).astype(float)
    for col in CATEGORICAL:
        values = df[col].fillna("").astype(object).replace("", NONE)
        if col == "complex_name":
            values = values.where(values.isin(spec["categories"][col]), OTHER)
        out[col] = pd.Categorical(values, categories=spec["categories"][col])
    external = [c for c in spec["columns"] if c in MACRO + MATERIALS]
    if external:
        months = df.published.dt.to_period("M")
        table = spec["external"].ffill()
        known = table.reindex(pd.PeriodIndex(months.unique()).union(table.index)).sort_index().ffill()
        for col in external:
            out[col] = months.map(known[col]).astype(float)
    return out[spec["columns"]]


def _codes(X):
    """Случайному лесу нужны числа: категории как коды, пропуск -1."""
    out = X.copy()
    for col in X.columns:
        if isinstance(X[col].dtype, pd.CategoricalDtype):
            out[col] = X[col].cat.codes.astype(float)
    return out


def _fit(X, y, rounds, valid=None, quantile=None):
    # Квантильная цель LightGBM несовместима с монотонными ограничениями, поэтому они только у точечной модели.
    if quantile is None:
        params = dict(BOOST, objective="huber", alpha=HUBER, monotone_constraints=[MONOTONE.get(c, 0) for c in X.columns])
    else:
        params = dict(BOOST, objective="quantile", alpha=quantile)
    data = lgb.Dataset(X, y)
    if valid is None:
        return lgb.train(params, data, num_boost_round=rounds)
    return lgb.train(params, data, num_boost_round=rounds, valid_sets=[lgb.Dataset(valid[0], valid[1], reference=data)],
                     callbacks=[lgb.early_stopping(60, verbose=False)])


def _inner(train):
    """Старые 80% обучающей части и новые 20%: подбор числа деревьев и калибровка интервала."""
    ordered = train.sort_values(["published", "id"])
    cut = int(len(ordered) * 0.8)
    return ordered.iloc[:cut], ordered.iloc[cut:]


def _rounds(train, columns, day, external):
    older, newer = _inner(train)
    spec = _spec(older, columns, day, external)
    y, y_valid = np.log(older.price_per_m2), np.log(newer.price_per_m2)
    booster = _fit(features(older, spec), y, MAX_ROUNDS, valid=(features(newer, spec), y_valid))
    return max(booster.best_iteration or MAX_ROUNDS, 30)


def _interval(train, columns, day, external, rounds):
    """Квантильный LightGBM с поправкой на новых 20% обучающей части (конформная калибровка)."""
    older, newer = _inner(train)
    spec = _spec(older, columns, day, external)
    X, y = features(older, spec), np.log(older.price_per_m2)
    trees = max(rounds, 150)
    low, high = _fit(X, y, trees, quantile=ALPHA), _fit(X, y, trees, quantile=1 - ALPHA)
    X_new, y_new = features(newer, spec), np.log(newer.price_per_m2).to_numpy()
    errors = np.maximum(low.predict(X_new) - y_new, y_new - high.predict(X_new))
    level = min(1.0, math.ceil((len(errors) + 1) * (1 - 2 * ALPHA)) / len(errors))
    return {"low": low, "high": high, "spec": spec, "adjust": float(np.quantile(errors, level))}


def _bounds(model, df, point=None):
    X = features(df, model["spec"])
    low = np.exp(model["low"].predict(X) - model["adjust"])
    high = np.exp(model["high"].predict(X) + model["adjust"])
    if point is not None:
        low, high = np.minimum(low, point), np.maximum(high, point)
    return low, high


def baseline_fit(train, min_count=3):
    """Базовая модель: медиана по району, типу, комнатам. Мало строк в ячейке: более широкая ячейка."""
    frame = _baseline_frame(train).assign(y=train.price_per_m2.to_numpy())
    chain = [["district", "property_type", "rooms"], ["district", "property_type"], ["property_type", "rooms"], ["property_type"]]
    tables = []
    for keys in chain:
        grouped = frame.groupby(keys, observed=True).y.agg(["median", "size"])
        tables.append((keys, grouped.loc[grouped["size"] >= min_count, "median"]))
    return {"tables": tables, "overall": float(frame.y.median())}


def _baseline_frame(df):
    return pd.DataFrame({"district": df.district.fillna("").astype(object), "property_type": df.property_type.astype(object),
                         "rooms": pd.to_numeric(df.rooms, errors="coerce").fillna(-1).astype(int)})


def baseline_predict(model, df):
    frame = _baseline_frame(df)
    pred = pd.Series(np.nan, index=frame.index, dtype=float)
    for keys, table in model["tables"]:
        index = pd.MultiIndex.from_frame(frame[keys]) if len(keys) > 1 else pd.Index(frame[keys[0]])
        found = pd.Series(table.reindex(index).to_numpy(), index=frame.index, dtype=float)
        pred = pred.fillna(found)
    return pred.fillna(model["overall"]).to_numpy()


def scores(fact, pred, low=None, high=None):
    """MAE, MAPE и R² в долларах за м², а не в логарифмах: так их читает заказчик."""
    fact, pred = np.asarray(fact, dtype=float), np.asarray(pred, dtype=float)
    if not len(fact):
        return {"n": 0}
    residual = ((fact - fact.mean()) ** 2).sum()
    out = {"mae": float(np.abs(fact - pred).mean()), "mape": float((np.abs(fact - pred) / fact).mean() * 100),
           "r2": float(1 - ((fact - pred) ** 2).sum() / residual) if residual else None, "n": int(len(fact))}
    if low is not None:
        out["coverage"] = float(((fact >= low) & (fact <= high)).mean() * 100)
    return out


def evaluate(train, test, columns, day, external):
    """Обучить все алгоритмы на train и измерить на test."""
    spec = _spec(train, columns, day, external)
    X, y = features(train, spec), np.log(train.price_per_m2)
    X_test = features(test, spec)
    rounds = _rounds(train, columns, day, external)
    booster = _fit(X, y, rounds)
    point = np.exp(booster.predict(X_test))
    interval = _interval(train, columns, day, external, rounds)
    low, high = _bounds(interval, test, point)
    forest = RandomForestRegressor(**FOREST).fit(_codes(X), y)
    boosting = GradientBoostingRegressor(**SK_BOOSTING).fit(_codes(X).fillna(-1), y)  # пропуски этот алгоритм не принимает
    preds = {"baseline": baseline_predict(baseline_fit(train), test), "random_forest": np.exp(forest.predict(_codes(X_test))),
             "gradient_boosting": np.exp(boosting.predict(_codes(X_test).fillna(-1))), "lightgbm": point}
    fact = test.price_per_m2.to_numpy()
    apartments = (test.property_type == "apartment").to_numpy()
    table, flats = {}, {}
    for name, pred in preds.items():
        bounds = (low, high) if name == "lightgbm" else (None, None)
        table[name] = scores(fact, pred, *bounds)
        flat_bounds = (low[apartments], high[apartments]) if name == "lightgbm" else (None, None)
        flats[name] = scores(fact[apartments], pred[apartments], *flat_bounds)
    return {"table": table, "apartments": flats, "booster": booster, "spec": spec, "rounds": rounds, "point": point}


def _mape_only(train, test, columns, day, external):
    spec = _spec(train, columns, day, external)
    booster = _fit(features(train, spec), np.log(train.price_per_m2), _rounds(train, columns, day, external))
    return scores(test.price_per_m2, np.exp(booster.predict(features(test, spec))))["mape"]


def check_external(train, test, day, table):
    """Раздел 10, правило 5: ряды входят в модель, только если снижают ошибку и на хвосте обучения, и на проверке."""
    columns, result = NUMERIC + CATEGORICAL, {}
    older, newer = _inner(train)
    without = {"valid": _mape_only(older, newer, columns, day, table), "holdout": _mape_only(train, test, columns, day, table)}
    for name, group in (("macro", MACRO), ("materials", MATERIALS)):
        usable = _usable(table, group) if not table.empty else []
        if not usable:
            result[name] = {"on": False, "reason": "рядов нет или в них меньше полугода значений, признак выключен"}
            continue
        wider = columns + usable
        with_group = {"valid": _mape_only(older, newer, wider, day, table), "holdout": _mape_only(train, test, wider, day, table)}
        better = with_group["valid"] < without["valid"] and with_group["holdout"] < without["holdout"]
        result[name] = {"on": better, "columns": usable, "valid_mape_without": without["valid"], "valid_mape_with": with_group["valid"],
                        "holdout_mape_without": without["holdout"], "holdout_mape_with": with_group["holdout"],
                        "reason": "снижает ошибку на отложенных данных, включён" if better else "ошибку не снижает, выключен"}
    return result


def sanity(booster, sample, spec, n=300, seed=42):
    """Раздел 16: при росте площади общая цена не падает; ближе к центру цена за м² не ниже. Доля объектов, где это так."""
    rows = sample.sample(min(n, len(sample)), random_state=seed)
    total = []
    for factor in (0.8, 1.0, 1.25, 1.5):
        changed = rows.assign(area=rows.area.astype(float) * factor)
        total.append(np.exp(booster.predict(features(changed, spec))) * changed.area.to_numpy())
    total = np.array(total)
    area_ok = (np.diff(total, axis=0) >= 0).all(axis=0)
    center_lat, center_lng = settings.CITY_CENTER
    closer = rows.assign(lat=rows.lat + (center_lat - rows.lat) * 0.3, lng=rows.lng + (center_lng - rows.lng) * 0.3)
    base = booster.predict(features(rows, spec))
    near = booster.predict(features(closer, spec))
    gaps = near - base
    return {"area_share": float(area_ok.mean() * 100), "center_share": float((gaps >= -1e-9).mean() * 100),
            "center_median_gap_pct": float(np.median((np.exp(gaps) - 1) * 100)), "n": int(len(rows))}


def contributions(booster, X):
    """pred_contrib LightGBM — это значения SHAP: вклад каждого признака в логарифм цены плюс общий уровень."""
    return booster.predict(X, pred_contrib=True)


def _importances(booster, X):
    values = np.abs(contributions(booster, X)[:, :-1]).mean(axis=0)
    share = values / (values.sum() or 1) * 100
    order = np.argsort(-share)
    return [[LABELS.get(X.columns[i], X.columns[i]), round(float(share[i]), 2)] for i in order if share[i] > 0]


def latlng_variant(train, test, columns, day, table):
    """Для записи: что дали бы свободные широта и долгота на той же проверке."""
    wider = columns + LATLNG
    spec = _spec(train, wider, day, table)
    booster = _fit(features(train, spec), np.log(train.price_per_m2), _rounds(train, wider, day, table))
    check = sanity(booster, test, spec)
    return {"mape": scores(test.price_per_m2, np.exp(booster.predict(features(test, spec))))["mape"],
            "center_share": check["center_share"], "area_share": check["area_share"]}


def split_note(time_mape, random_mape):
    """Объяснение разницы делений по настоящим числам."""
    gap = time_mape - random_mape
    if gap > 0.3:
        head = (f"Случайное деление выглядит лучше: MAPE {num(random_mape, 1)}% против {num(time_mape, 1)}% при делении по времени. "
                "Это оптимистичная цифра. Вероятная причина: в обучение попадают более новые объявления и соседи из того же дома "
                "и того же продавца, а в настоящей работе модель оценивает объявления, которых ещё не видела.")
    elif gap < -0.3:
        head = (f"Здесь деление по времени дало меньшую ошибку: MAPE {num(time_mape, 1)}% против {num(random_mape, 1)}% при случайном. "
                "Возможная причина: в проверку случайного деления попадают и старые объявления, у которых цена дальше от рынка. "
                "Отдельно это не измерялось, и разница не доказывает, что утечки нет.")
    else:
        head = (f"Разницы почти нет: MAPE {num(time_mape, 1)}% при делении по времени и {num(random_mape, 1)}% при случайном. "
                "Заметного выигрыша от подглядывания в будущее на этих данных не видно.")
    return head + " Публикуется и сравнивается только цифра деления по времени."


def train_deal(deal, day=None):
    """Обучить и сравнить модели одной сделки. Вернуть строку ModelVersion или None, если данных нет совсем."""
    day = min(day or timezone.localdate(), marts.latest_date() or date.max)  # срок экспозиции считается от даты данных
    stamp = day.strftime("%Y%m%d")
    df = load(deal, day)
    data_version = f"{day}, {len(df)} строк"
    if len(df) < MIN_ROWS:
        reason = f"Модель не обучалась: строк сделки {len(df)}, нужно не меньше {MIN_ROWS}."
        return registry.save("valuation", deal, f"A-{deal}-{stamp}-skip", "нет", metrics={"skipped": reason},
                             data_version=data_version, notes=reason, status="rejected")
    train, test, window = time_split(df)
    if len(train) < MIN_TEST:
        reason = f"Модель не обучалась: до окна проверки {window} дней осталось {len(train)} строк."
        return registry.save("valuation", deal, f"A-{deal}-{stamp}-skip", "нет", metrics={"skipped": reason},
                             data_version=data_version, notes=reason, status="rejected")
    table = external_series()
    external = check_external(train, test, day, table)
    columns = NUMERIC + CATEGORICAL
    for result in external.values():
        if result["on"]:
            columns = columns + result["columns"]
    timed = evaluate(train, test, columns, day, table)
    shuffled_test = df.sample(n=len(test), random_state=42)
    random_part = evaluate(df.drop(shuffled_test.index), shuffled_test, columns, day, table)
    light, base = timed["table"]["lightgbm"], timed["table"]["baseline"]
    check = sanity(timed["booster"], test, timed["spec"])
    notes = []
    if window != WINDOW_DAYS:
        notes.append(f"В последних 4 неделях меньше {MIN_TEST} строк: окно проверки расширено до {window} дней.")
    flat_mape = timed["apartments"]["lightgbm"].get("mape")
    forest = timed["table"]["random_forest"]
    if forest["mape"] < light["mape"]:
        notes.append(f"Random Forest на этой проверке точнее: MAPE {num(forest['mape'], 1)}% против {num(light['mape'], 1)}%. "
                     "Рабочим оставлен LightGBM: только он даёт интервал, вклад признаков и монотонность по расстоянию до центра.")
    if light["r2"] is not None and light["r2"] < 0.1:
        notes.append(f"R² равен {num(light['r2'], 2)}: на проверке модель почти не объясняет разброс цен, хотя средняя ошибка ниже базовой.")
    if abs(light["coverage"] - 80) > 5:
        notes.append(f"Покрытие интервала {num(light['coverage'], 1)}% при цели 80%: интервал {'уже' if light['coverage'] < 80 else 'шире'}, чем нужно.")
    if check["area_share"] < 100:
        notes.append(f"Общая цена не падает при росте площади только у {num(check['area_share'], 1)}% проверенных объектов: у остальных правило нарушено.")
    if deal == "sale" and flat_mape is not None and flat_mape > TARGET_MAPE:
        notes.append(f"Цель MAPE {num(TARGET_MAPE)}% для продажи квартир не достигнута: {num(flat_mape, 1)}%.")
    # Для работы модель учится на всех строках; метрики выше остаются от отложенной части.
    spec = _spec(df, columns, day, table)
    X, y = features(df, spec), np.log(df.price_per_m2)
    rounds = _rounds(df, columns, day, table)
    booster = _fit(X, y, rounds)
    interval = _interval(df, columns, day, table, rounds)
    metrics = {
        "algorithms": timed["table"], "apartments": timed["apartments"], "random_split": random_part["table"],
        "split_note": split_note(light["mape"], random_part["table"]["lightgbm"]["mape"]), "sanity": check,
        "external": external, "latlng_variant": latlng_variant(train, test, columns, day, table), "target_mape": TARGET_MAPE, "n_train": int(len(train)), "n_test": int(len(test)),
        "window_days": window, "test_from": str(test.published.min().date()), "test_to": str(test.published.max().date()),
    }
    points = np.random.default_rng(42).permutation(len(test))[:400]
    params = {"columns": columns, "rounds": rounds, "alpha": ALPHA, "monotone": MONOTONE, "params": {k: v for k, v in BOOST.items()},
              "holdout": [[round(float(test.price_per_m2.iloc[i]), 2), round(float(timed["point"][i]), 2)] for i in points]}
    version = f"A-{deal}-{stamp}-{registry.data_hash(df.id.tolist(), df.price_per_m2.round(2).tolist(), columns)}"
    bundle = {"version": version, "deal": deal, "booster": booster, "spec": spec, "interval": interval}
    row = registry.save("valuation", deal, version, "lightgbm", metrics=metrics, params=params,
                        importances=_importances(booster, X), data_version=data_version, artifact=bundle,
                        notes=" ".join(notes), error=light["mape"], baseline=base["mape"])
    _bundles.pop(version, None)
    return row


def _bundle(deal):
    row = registry.active("valuation", deal)
    if not row:
        return None
    if row.version not in _bundles:
        _bundles[row.version] = registry.load_artifact(row)
    return _bundles[row.version]


def score_all():
    """Оценить все активные объявления рабочими моделями, затем пересобрать витрину последней даты (нужно для доли выгодных)."""
    total = 0
    for deal, _ in Property.DEALS:
        bundle = _bundle(deal)
        qs = Property.objects.filter(is_active=True, deal_type=deal)
        if bundle is None:
            qs.exclude(est_version="").update(est_ppm2=None, est_low=None, est_high=None, est_diff_pct=None, est_version="")
            continue
        qs.filter(lat__isnull=True).exclude(est_version="").update(est_ppm2=None, est_low=None, est_high=None, est_diff_pct=None, est_version="")
        df = _frame(qs.filter(lat__isnull=False, lng__isnull=False))
        if df.empty:
            continue
        point = np.exp(bundle["booster"].predict(features(df, bundle["spec"])))
        low, high = _bounds(bundle["interval"], df, point)
        rows = []
        for i, pk in enumerate(df.id):
            rows.append(Property(pk=pk, est_ppm2=round(float(point[i]), 2), est_low=round(float(low[i]), 2),
                                 est_high=round(float(high[i]), 2), est_version=bundle["version"],
                                 est_diff_pct=round(float((df.price_per_m2.iloc[i] - point[i]) / point[i] * 100), 2)))
        Property.objects.bulk_update(rows, ["est_ppm2", "est_low", "est_high", "est_diff_pct", "est_version"], batch_size=500)
        total += len(rows)
    latest = marts.latest_date()
    if latest:
        marts.build_day(latest)
    maps.invalidate()
    return total


def train_all(day=None):
    """Шаг конвейера: обе сделки, затем оценки объявлений."""
    day = day or timezone.localdate()
    rows = [train_deal(deal, day) for deal, _ in Property.DEALS]
    return rows, score_all()


def _hex_median(cell, deal):
    latest = marts.latest_date()
    if not latest or not cell:
        return None
    row = FactHexPriceDaily.objects.filter(hex_id=cell, resolution=8, date_id=marts.date_key(latest), deal_type=deal,
                                           property_type="all", rooms_group="all").first()
    return {"median": row.median_ppm2, "count": row.count} if row else None


def _nearest_district(cell, deal):
    """Район точки на форме: чаще всего встречающийся среди объявлений этой и соседних сот."""
    rows = clean_qs().filter(deal_type=deal, hex_r8__in=list(geo.neighbors(cell))).exclude(district="").values_list("district", flat=True)
    names = pd.Series(list(rows), dtype=object)
    return names.mode().iloc[0] if len(names) else ""


def predict_one(data):
    """Оценка объекта для формы и API. data: lat, lng, area, deal, ptype, rooms, floor, floors_total, condition, material, series, year_built, price."""
    deal = data.get("deal", "sale")
    bundle = _bundle(deal)
    if bundle is None:
        raise ValuationError("no_model", "Рабочей модели для этой сделки нет: данных мало или обучение ещё не запускалось.")
    lat, lng = float(data["lat"]), float(data["lng"])
    cell = geo.hex_cells(lat, lng)["hex_r8"]
    row = {"lat": lat, "lng": lng, "area": float(data["area"]), "hex_r8": cell, "property_type": data.get("ptype") or "apartment",
           "rooms": data.get("rooms"), "floor": data.get("floor"), "floors_total": data.get("floors_total"),
           "condition": data.get("condition") or "unknown", "material": data.get("material") or "unknown",
           "series": data.get("series") or "", "complex_name": "", "year_built": data.get("year_built"), "price_drops": 0,
           "district": data.get("district") or _nearest_district(cell, deal),
           "published": pd.Timestamp(bundle["spec"]["day"])}
    df = pd.DataFrame([row])
    X = features(df, bundle["spec"])
    point = np.exp(bundle["booster"].predict(X))
    low, high = _bounds(bundle["interval"], df, point)
    contrib = contributions(bundle["booster"], X)[0]
    parts = sorted(zip(X.columns, contrib[:-1]), key=lambda p: -abs(p[1]))
    shown = [p for p in parts[:9] if abs(p[1]) >= SMALL_PART]  # вклад меньше полупроцента на графике читался бы как ноль
    top = [(LABELS.get(name, name), float((math.exp(v) - 1) * 100)) for name, v in shown]
    rest = float(sum(v for name, v in parts if (name, v) not in shown))
    if abs(rest) >= SMALL_PART:
        top.append(("Остальные признаки", (math.exp(rest) - 1) * 100))
    ppm2, area = float(point[0]), float(data["area"])
    price = data.get("price")
    total = ppm2 * area
    return {"ppm2": ppm2, "low": float(low[0]), "high": float(high[0]), "total": total, "total_low": float(low[0]) * area,
            "total_high": float(high[0]) * area, "hex": cell, "hex_median": _hex_median(cell, deal), "district": row["district"],
            "contributions": top, "base_ppm2": float(math.exp(contrib[-1])), "version": bundle["version"], "deal": deal,
            "diff_pct": (float(price) - total) / total * 100 if price else None, "price": float(price) if price else None}
