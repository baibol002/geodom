"""Модель B: прогноз медианы цены за м² города, района и соты на 1, 3, 6 месяцев (раздел 10 ТЗ).

Качество меряется скользящей проверкой: каждая точка отсечения видит только прошлое. Модель публикуется,
только если на этой проверке она лучше наивного прогноза; иначе публикуется наивный с честной меткой.
"""
import math
import warnings
from datetime import date

import numpy as np
import pandas as pd
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from config.charts import num
from realty.selectors import clean_qs
from warehouse import marts
from warehouse.models import FactForecast, FactMacro, FactMaterialPrice, FactMonthlyPrice

from . import registry

HORIZONS = (1, 3, 6)
MIN_OBS = 5  # месяц с меньшим числом объявлений не считается наблюдением
HEX_MIN = 10  # сота получает свой ряд при таком числе объявлений в месяц
SHORT = 12  # меньше месяцев истории: только город и районы, горизонт до 3, «предварительный»
SEASONAL = 18  # сезонность только при такой длине истории
SEASONAL_FIT = 24  # ETS и SARIMAX оценивают сезонность минимум по двум полным годам
MIN_TRAIN = 6  # столько наблюдений должна видеть модель в точке отсечения
MIN_POINTS = 3  # меньше точек проверки на 3 месяца: сравнение ничего не значит, модель не публикуется
ORIGINS = 10  # сколько последних точек отсечения проверять
STALE = 3  # ряд, замолчавший дольше, прогноз не получает
TARGET_GAIN = 15.0  # цель для города: на 3 месяца на 15% лучше наивного
MIN_GLOBAL = 30  # меньше обучающих строк: LightGBM по лагам в этой точке не считается
GLOBAL_PARAMS = dict(objective="regression", learning_rate=0.05, num_leaves=7, min_data_in_leaf=8, feature_fraction=0.9,
                     lambda_l2=1.0, verbosity=-1, seed=42, deterministic=True, force_row_wise=True, num_threads=4)
GLOBAL_ROUNDS = 80
LAG_COLUMNS = ["l1", "l2", "l3", "l6", "l12", "vol", "month", "scope", "count"]

ALGO_LABELS = {"naive": "Наивный: как в последнем месяце", "seasonal_naive": "Сезонно-наивный: как год назад",
               "ets": "ETS", "sarimax": "SARIMAX", "sarimax_x": "SARIMAX с внешними рядами",
               "lgbm": "LightGBM по лагам, одна модель на все ячейки", "district_gap": "Прогноз района с разрывом соты"}
SCOPE_LABELS = {"city": "город", "district": "районы", "hex": "соты"}


def basis_for(deal):
    """Раздел 10: снимки, если их 12 месяцев и больше; иначе ряд по датам публикации, он всегда предварительный."""
    months = FactMonthlyPrice.objects.filter(scope="city", key=settings.CITY_NAME, deal_type=deal, property_type="all",
                                             basis="snapshot", count__gte=MIN_OBS).count()
    return "snapshot" if months >= SHORT else "published"


def _latest_month(rows, basis):
    """Ряд по датам публикации считает поток новых объявлений: за первые дни месяца он случаен, такой месяц не берём."""
    latest = marts.latest_date()
    if basis == "published" and latest and latest.day < 15:
        return pd.Period(latest, "M") - 1
    return rows.month.max()


def load_series(deal, basis, day=None):
    """Ряды сделки: {(scope, key): DataFrame с месячным индексом, y и count}. y пустой, где объявлений меньше 5."""
    rows = pd.DataFrame(list(FactMonthlyPrice.objects.filter(deal_type=deal, property_type="all", basis=basis)
                             .values("scope", "key", "month", "count", "median_ppm2")))
    if rows.empty:
        return {}
    rows["month"] = pd.PeriodIndex(pd.to_datetime(rows.month), freq="M")
    rows = rows[rows.month <= _latest_month(rows, basis)]
    if day:
        rows = rows[rows.month <= pd.Period(day, "M")]
    series = {}
    for (scope, key), part in rows.groupby(["scope", "key"]):
        part = part.set_index("month").sort_index()
        valid = part.index[part["count"] >= MIN_OBS]
        if not len(valid):
            continue
        index = pd.period_range(valid.min(), valid.max(), freq="M")
        frame = pd.DataFrame({"count": part["count"].reindex(index).fillna(0).astype(int), "y": part.median_ppm2.reindex(index).astype(float)})
        frame.loc[frame["count"] < MIN_OBS, "y"] = np.nan
        series[(scope, key)] = frame
    return series


def fact_rows(scope, key, deal, basis):
    """Факт для страницы и API: те же месяцы, что видит модель."""
    frame = load_series_one(scope, key, deal, basis)
    if frame is None:
        return []
    return [{"month": month.to_timestamp().date(), "median": float(row.y), "count": int(row["count"])}
            for month, row in frame.iterrows() if not np.isnan(row.y)]


def load_series_one(scope, key, deal, basis):
    rows = pd.DataFrame(list(FactMonthlyPrice.objects.filter(scope=scope, key=key, deal_type=deal, property_type="all", basis=basis)
                             .values("month", "count", "median_ppm2")))
    if rows.empty:
        return None
    rows["month"] = pd.PeriodIndex(pd.to_datetime(rows.month), freq="M")
    rows = rows[rows.month <= _latest_month(rows, basis)].set_index("month").sort_index()
    rows.loc[rows["count"] < MIN_OBS, "median_ppm2"] = np.nan
    return rows.rename(columns={"median_ppm2": "y"})[["y", "count"]]


def exog_series():
    """Внешние ряды помесячно: курс, учётная ставка, индекс стройматериалов со сдвигом 3 месяца."""
    frames = []
    macro = pd.DataFrame(list(FactMacro.objects.values("date__date", "usd_kgs", "policy_rate")))
    if not macro.empty:
        macro["month"] = pd.PeriodIndex(pd.to_datetime(macro.pop("date__date")), freq="M")
        frames.append(macro.groupby("month")[["usd_kgs", "policy_rate"]].last().astype(float))
    index = pd.DataFrame(list(FactMaterialPrice.objects.filter(material__code="build_index").values("date__date", "price_kgs")))
    if not index.empty:
        index["month"] = pd.PeriodIndex(pd.to_datetime(index.pop("date__date")), freq="M")
        part = index.groupby("month")[["price_kgs"]].last().astype(float).rename(columns={"price_kgs": "build_index"})
        part.index = part.index + 3
        frames.append(part)
    if not frames:
        return pd.DataFrame()
    table = pd.concat(frames, axis=1).sort_index()
    good = [c for c in table.columns if table[c].notna().sum() >= SHORT and table[c].nunique() >= 3]
    return table[good]


def _naive(train, steps, exog=None):
    return np.repeat(float(train.iloc[-1]), steps)


def _seasonal_naive(train, steps, exog=None):
    return np.array([float(train.iloc[-12 + (h % 12)]) for h in range(steps)])


def _ets(train, steps, exog=None):
    from statsmodels.tsa.holtwinters import ExponentialSmoothing
    n = len(train)
    seasonal = n >= SEASONAL_FIT
    model = ExponentialSmoothing(np.log(train.to_numpy(dtype=float)), trend="add" if n >= SHORT else None,
                                 damped_trend=n >= SHORT, seasonal="add" if seasonal else None,
                                 seasonal_periods=12 if seasonal else None)
    return np.exp(model.fit().forecast(steps))


def _exog_frames(train, steps, exog):
    """В точке отсечения будущих значений нет: дальше тянем последнее известное."""
    known = exog[exog.index <= train.index[-1]].reindex(train.index).ffill().bfill()
    if known.isna().any().any():
        raise ValueError("внешний ряд не покрывает историю")
    return known.to_numpy(), np.repeat(known.to_numpy()[-1:], steps, axis=0)


def _sarimax(train, steps, exog=None):
    from statsmodels.tsa.statespace.sarimax import SARIMAX
    seasonal = (0, 1, 1, 12) if len(train) >= SEASONAL_FIT else (0, 0, 0, 0)
    past, future = _exog_frames(train, steps, exog) if exog is not None else (None, None)
    model = SARIMAX(np.log(train.to_numpy(dtype=float)), exog=past, order=(1, 1, 0), seasonal_order=seasonal,
                    enforce_stationarity=False, enforce_invertibility=False)
    return np.exp(model.fit(disp=False, maxiter=40).forecast(steps, exog=future))


FORECASTERS = {"naive": _naive, "seasonal_naive": _seasonal_naive, "ets": _ets, "sarimax": _sarimax, "sarimax_x": _sarimax}


def available(scope, n, has_exog):
    """Какие алгоритмы допустимы при такой длине истории. SARIMAX считается только для города: иначе проверка идёт десятки минут."""
    names = ["naive"]
    if n >= SEASONAL:
        names.append("seasonal_naive")
    if n >= MIN_TRAIN:
        names.append("ets")
    if scope == "city" and n >= SHORT:
        names.append("sarimax")
        if has_exog:
            names.append("sarimax_x")
    return names


def _lag_table(series):
    """Строки для LightGBM по лагам: изменения в логарифме относительно текущего месяца."""
    rows = []
    for (scope, key), frame in series.items():
        y = np.log(frame.y.interpolate(limit_area="inside")).to_numpy()
        counts = frame["count"].to_numpy()
        for i, month in enumerate(frame.index):
            lag = lambda k: y[i] - y[i - k] if i >= k else np.nan
            diffs = np.diff(y[max(0, i - 6):i + 1])
            rows.append({"scope_name": scope, "key": key, "t": month, "y_log": y[i], "l1": lag(1), "l2": lag(2), "l3": lag(3), "l6": lag(6),
                         "l12": lag(12), "vol": float(diffs.std()) if len(diffs) > 1 else np.nan, "month": month.month,
                         "scope": {"city": 0, "district": 1, "hex": 2}[scope], "count": math.log1p(counts[i])})
    table = pd.DataFrame(rows)
    actual = {(scope, key, month): value for (scope, key), frame in series.items() for month, value in frame.y.items() if not np.isnan(value)}
    table["observed"] = [actual.get((a, b, c)) for a, b, c in zip(table.scope_name, table.key, table.t)]
    return table


def _global_models(table, before):
    """Одна модель на все ячейки на каждый горизонт. Обучающая пара допускается, только если месяц цели раньше before."""
    import lightgbm as lgb
    models = {}
    for h in HORIZONS:
        future = table[["scope_name", "key", "t", "y_log", "observed"]].copy()
        future["t"] = future.t - h
        pairs = table.merge(future.rename(columns={"y_log": "target_log", "observed": "target"}), on=["scope_name", "key", "t"], suffixes=("", "_f"))
        pairs = pairs[pairs.target.notna() & (pairs.t + h < before)]
        if len(pairs) < MIN_GLOBAL:
            continue
        models[h] = lgb.train(GLOBAL_PARAMS, lgb.Dataset(pairs[LAG_COLUMNS].astype(float), pairs.target_log - pairs.y_log),
                              num_boost_round=GLOBAL_ROUNDS)
    return models


def _scale(train):
    """Знаменатель MASE: средняя ошибка наивного прогноза на один месяц на обучающей части."""
    diffs = np.abs(np.diff(train.to_numpy(dtype=float)))
    return float(diffs.mean()) if len(diffs) else np.nan


def backtest(series, exog, origins=ORIGINS):
    """Скользящая проверка: для каждой точки отсечения (первого прогнозируемого месяца) модель видит только прошлое."""
    rows = []
    months = sorted({m for frame in series.values() for m in frame.index[frame.y.notna()]})
    if not months:
        return pd.DataFrame(columns=["scope", "key", "algo", "h", "origin", "target", "y", "pred", "scale"])
    last = months[-1]
    start = max(months[0] + MIN_TRAIN, last - origins + 1)
    table = _lag_table(series)
    for origin in pd.period_range(start, last, freq="M"):
        models = _global_models(table, origin)
        for (scope, key), frame in series.items():
            targets = {h: origin + h - 1 for h in HORIZONS if origin + h - 1 in frame.index and not np.isnan(frame.y.get(origin + h - 1))}
            past = frame.y[frame.index < origin]
            if not targets or past.notna().sum() < MIN_TRAIN or np.isnan(past.iloc[-1]):
                continue
            train = past.interpolate(limit_area="inside").dropna()
            scale = _scale(train)
            for name in available(scope, len(train), not exog.empty):
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        pred = FORECASTERS[name](train, max(HORIZONS), exog if name == "sarimax_x" else None)
                except Exception:
                    continue  # сбой алгоритма в одной точке не отменяет проверку остальных
                rows += [dict(scope=scope, key=key, algo=name, h=h, origin=origin, target=m, y=float(frame.y[m]),
                              pred=float(pred[h - 1]), scale=scale) for h, m in targets.items()]
            current = table[(table.scope_name == scope) & (table.key == key) & (table.t == origin - 1)]
            for h, m in targets.items():
                if h in models and len(current):
                    change = models[h].predict(current[LAG_COLUMNS].astype(float))[0]
                    rows.append(dict(scope=scope, key=key, algo="lgbm", h=h, origin=origin, target=m, y=float(frame.y[m]),
                                     pred=float(math.exp(current.y_log.iloc[0] + change)), scale=scale))
    return pd.DataFrame(rows, columns=["scope", "key", "algo", "h", "origin", "target", "y", "pred", "scale"])


def smape(y, pred):
    y, pred = np.asarray(y, dtype=float), np.asarray(pred, dtype=float)
    return float((2 * np.abs(y - pred) / (np.abs(y) + np.abs(pred))).mean() * 100)


def _coverage(part):
    """Покрытие без подглядывания: ширина интервала берётся только из ошибок, цель которых уже наступила к этой точке."""
    errors = np.abs(np.log(part.y / part.pred))
    hits, seen = [], 0
    for origin in sorted(part.origin.unique()):
        current = part.origin == origin
        prior = errors[part.target < origin]
        if len(prior) >= MIN_POINTS:
            half = np.quantile(prior, 0.8)
            hits += list(errors[current] <= half)
    return (float(np.mean(hits) * 100), len(hits)) if len(hits) >= MIN_POINTS else (None, len(hits))


def summarize(rows):
    """Рейтинг алгоритмов: уровень → горизонт → алгоритм → sMAPE, MASE, покрытие, число точек."""
    out = {}
    for (scope, h, algo), part in rows.groupby(["scope", "h", "algo"]):
        scaled = (np.abs(part.y - part.pred) / part.scale).replace([np.inf, -np.inf], np.nan).dropna()
        coverage, checked = _coverage(part)
        out.setdefault(scope, {}).setdefault(f"h{h}", {})[algo] = {
            "smape": smape(part.y, part.pred), "mase": float(scaled.mean()) if len(scaled) else None,
            "coverage": coverage, "coverage_n": checked, "n": int(len(part))}
    return out


def compare(rows, algo, horizon=3):
    """Ошибка алгоритма и наивного на одних и тех же точках. Возвращает (sMAPE алгоритма, sMAPE наивного, число точек)."""
    naive = rows[(rows.algo == "naive") & (rows.h == horizon)]
    part = rows[(rows.algo == algo) & (rows.h == horizon)]
    both = part.merge(naive, on=["key", "origin"], suffixes=("", "_naive"))
    if not len(both):
        return None, None, 0
    return smape(both.y, both.pred), smape(both.y_naive, both.pred_naive), int(len(both))


def choose(rows, scope):
    """Лучший алгоритм уровня по ошибке на 3 месяца. Возвращает (алгоритм, sMAPE, sMAPE наивного, точек); нехватка точек: алгоритм None."""
    part = rows[rows.scope == scope]
    naive_rows = part[(part.algo == "naive") & (part.h == 3)]
    if len(naive_rows) < MIN_POINTS:
        return None, None, None, len(naive_rows)
    candidates = []
    for algo in part.algo.unique():
        if algo != "naive":
            error, naive, points = compare(part, algo)
            if points >= max(MIN_POINTS, 0.8 * len(naive_rows)):
                candidates.append((error, algo, naive, points))
    if not candidates:
        naive_error = smape(naive_rows.y, naive_rows.pred)
        return "naive", naive_error, naive_error, len(naive_rows)
    error, algo, naive, points = min(candidates, key=lambda c: c[0])
    return (algo if error < naive else "naive"), error, naive, points


def _half_width(rows, scope, key, algo, h):
    """Половина интервала 80% в логарифме: из ошибок проверки ряда, затем уровня; если их нет, широкий интервал."""
    level = rows[(rows.scope == scope) & (rows.algo == algo)]
    own = level[(level.key == key) & (level.h == h)]
    pooled = level[level.h == h]
    for part in (own, pooled):
        if len(part) >= 5:
            return float(np.quantile(np.abs(np.log(part.y / part.pred)), 0.8))
    known = np.abs(np.log(level.y / level.pred)) if len(level) else np.array([])
    base = max(0.10, float(np.quantile(known, 0.9))) if len(known) else 0.15
    return base * math.sqrt(h)


def _final_forecast(algo, frame, exog, steps, table, models, last):
    """Прогноз по всей истории ряда. LightGBM работает только от последнего месяца ряда."""
    train = frame.y.interpolate(limit_area="inside").dropna()
    if algo == "lgbm":
        current = table[(table.scope_name == frame.attrs["scope"]) & (table.key == frame.attrs["key"]) & (table.t == last)]
        if not len(current):
            raise ValueError("ряд не дошёл до последнего месяца")
        return {h: float(math.exp(current.y_log.iloc[0] + models[h].predict(current[LAG_COLUMNS].astype(float))[0])) for h in models}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        pred = FORECASTERS[algo](train, steps, exog if algo == "sarimax_x" else None)
    gap = (last - train.index[-1]).n
    return {h: float(pred[gap + h - 1]) for h in HORIZONS}


def own_hex(frame):
    """Раздел 10: свой ряд соты, только если в ней стабильно 10 и больше объявлений в месяц."""
    good = frame["count"] >= HEX_MIN
    return int(good.sum()) >= SHORT and bool(good.tail(3).all())


def district_gap(hex_frame, district_frame):
    """Устойчивый разрыв «сота к району»: медиана отношения за последний год и разброс вокруг неё."""
    ratio = (hex_frame.y / district_frame.y.reindex(hex_frame.index)).dropna().tail(12)
    if len(ratio) < 3:
        return None
    gap = float(ratio.median())
    return gap, float(np.quantile(np.abs(np.log(ratio / gap)), 0.8))


def _hex_districts(deal):
    rows = pd.DataFrame(list(clean_qs().filter(deal_type=deal).exclude(district="").exclude(hex_r8="").values("hex_r8", "district")))
    if rows.empty:
        return {}
    return rows.groupby("hex_r8").district.agg(lambda s: s.mode().iloc[0]).to_dict()


def run_deal(deal, day=None):
    """Проверить алгоритмы, записать версию и прогнозы сделки. Повторный запуск за ту же дату даёт те же строки."""
    day = min(day or timezone.localdate(), marts.latest_date() or date.max)  # версия и дата прогноза идут от даты данных
    stamp = day.strftime("%Y%m%d")
    basis = basis_for(deal)
    everything = load_series(deal, basis, day)
    city = everything.get(("city", settings.CITY_NAME))
    if city is None or city.y.notna().sum() < MIN_TRAIN:
        months = int(city.y.notna().sum()) if city is not None else 0
        reason = (f"Истории слишком мало: в ряду города {months} месяцев с 5 и более объявлениями, нужно не меньше {MIN_TRAIN}. "
                  "Прогноз не публикуется даже наивный.")
        FactForecast.objects.filter(deal_type=deal, target_month__gte=day.replace(day=1)).delete()
        registry.save("forecast", deal, f"B-{deal}-{stamp}-skip", "нет", metrics={"skipped": reason}, status="rejected", notes=reason,
                      params={"basis": basis, "months": months, "preliminary": True}, data_version=f"{day}, {months} мес., {basis}")
        return {"deal": deal, "rows": 0, "reason": reason}
    months = int(city.y.notna().sum())
    short = months < SHORT
    preliminary = short or basis == "published"
    horizons = tuple(h for h in HORIZONS if not short or h <= 3)
    last = city.index[-1]
    series = {}
    sparse = []
    for (scope, key), frame in everything.items():
        if scope == "hex":
            if short:
                continue  # меньше года истории: только город и районы
            if not own_hex(frame):
                sparse.append((key, frame))
                continue
        frame.attrs.update(scope=scope, key=key)
        series[(scope, key)] = frame
    exog = exog_series()
    rows = backtest(series, exog)
    summary = summarize(rows)
    levels = {}
    for scope in ("city", "district", "hex"):
        algo, error, naive, points = choose(rows, scope)
        levels[scope] = {"algo": algo, "error": error, "naive": naive, "points": points}
    head = levels["city"]
    notes = []
    if head["algo"] is None:
        notes.append(f"Скользящая проверка на 3 месяца для города: точек {head['points']}, нужно не меньше {MIN_POINTS}. "
                     "Сравнить модель с наивным прогнозом нельзя, поэтому модель не публикуется, показан наивный прогноз с широким интервалом.")
    elif head["algo"] == "naive":
        notes.append("Ни один алгоритм не обошёл наивный прогноз на проверке: опубликован наивный.")
    gain = None
    if head["algo"] and head["naive"]:
        gain = (head["naive"] - head["error"]) / head["naive"] * 100
        if gain < TARGET_GAIN:
            notes.append(f"Цель для города (на 3 месяца на {num(TARGET_GAIN)}% лучше наивного) не достигнута: {num(gain, 1)}%.")
    if not exog.empty:
        city_rows = rows[rows.scope == "city"]
        with_exog, without, points = None, None, 0
        if "sarimax_x" in set(city_rows.algo):
            with_exog, _, points = compare(city_rows, "sarimax_x")
            without, _, _ = compare(city_rows, "sarimax")
        if with_exog is not None and without is not None:
            better = with_exog < without
            notes.append(f"Внешние ряды в SARIMAX: sMAPE {num(with_exog, 2)}% против {num(without, 2)}% без них, "
                         + ("улучшают." if better else "не улучшают, в прогнозе не используются."))
    else:
        notes.append("Внешних рядов нужной длины нет: SARIMAX с ними не считался.")
    if basis == "published":
        notes.append("Ряд восстановлен по датам публикации ещё активных объявлений: это предварительные данные со смещением выживших.")
    version = f"B-{deal}-{stamp}-" + registry.data_hash(basis, sorted((k, f.y.round(2).tolist()) for k, f in everything.items()))
    table = _lag_table(series)
    models = _global_models(table, last + 1)
    produced, gains, skipped = [], {}, []
    district_preds = {}
    for (scope, key), frame in series.items():
        valid = frame.y.notna().sum()
        if valid < MIN_TRAIN or (last - frame.y.dropna().index[-1]).n > STALE:
            skipped.append(key)
            continue
        level_algo = levels[scope]["algo"] or "naive"
        part = rows[(rows.scope == scope) & (rows.key == key)]
        algo = "naive"
        if level_algo != "naive":
            error, naive, points = compare(part, level_algo)
            # Лучшая на уровне модель публикуется для ряда, только если и на нём она лучше наивного.
            if points >= MIN_POINTS and error < naive:
                algo = level_algo
                gains[f"{scope}:{key}"] = round((naive - error) / naive * 100, 1)
        try:
            preds = _final_forecast(algo, frame, exog, max(HORIZONS) + (last - frame.y.dropna().index[-1]).n, table, models, last)
        except Exception:
            algo = "naive"
            gains.pop(f"{scope}:{key}", None)
            preds = _final_forecast("naive", frame, exog, max(HORIZONS) + (last - frame.y.dropna().index[-1]).n, table, models, last)
        quality = "preliminary" if preliminary else ("beats_naive" if algo != "naive" else "naive_only")
        for h in horizons:
            if h not in preds:
                continue
            half = _half_width(rows, scope, key, algo, h)
            produced.append(FactForecast(scope=scope, key=key, deal_type=deal, target_month=(last + h).to_timestamp().date(), horizon=h,
                                         ppm2_pred=round(preds[h], 2), ppm2_low=round(preds[h] * math.exp(-half), 2),
                                         ppm2_high=round(preds[h] * math.exp(half), 2), model_version=version,
                                         algorithm=algo, quality=quality, created_on=day))
            if scope == "district":
                district_preds[(key, h)] = (preds[h], half)
    by_district = _sparse_hexes(sparse, everything, deal, horizons, district_preds, last, version, day)
    produced += by_district
    error_value = head["error"] if head["algo"] else None
    baseline_value = head["naive"] if head["algo"] else None
    status = "rejected" if error_value is None else None
    algorithm = head["algo"] or "naive"
    params = {"basis": basis, "months": months, "preliminary": preliminary, "short": short, "horizons": list(horizons),
              "levels": levels, "gains": gains, "demo": clean_qs().filter(source="demo").exists(),
              "hex_own": sum(1 for (s, _) in series if s == "hex"), "hex_by_district": len({f.key for f in by_district}),
              "skipped_series": len(skipped), "last_month": str(last)}
    metrics = {"levels": summary, "city_gain_h3_pct": gain, "target_gain_pct": TARGET_GAIN, "city_points_h3": head["points"], "months": months}
    row = registry.save("forecast", deal, version, algorithm, metrics=metrics, params=params, notes=" ".join(notes),
                        data_version=f"{day}, {months} мес., {basis}", error=error_value, baseline=baseline_value, status=status)
    # Модель обошла наивный, но хуже рабочей версии больше чем на 2%: прогноз рабочей версии остаётся на месте.
    keep_old = row.status != "active" and head["algo"] not in (None, "naive") and FactForecast.objects.filter(deal_type=deal).exists()
    if keep_old:
        return {"deal": deal, "rows": 0, "version": row.version, "status": row.status, "kept_previous": True, "gain": gain, "algo": head["algo"]}
    with transaction.atomic():
        first = (last + 1).to_timestamp().date()
        FactForecast.objects.filter(deal_type=deal, target_month__gte=first).delete()
        FactForecast.objects.bulk_create(produced, batch_size=500)
    return {"deal": deal, "rows": len(produced), "version": row.version, "status": row.status, "gain": gain, "algo": head["algo"],
            "months": months, "basis": basis, "points": head["points"]}


def _sparse_hexes(sparse, everything, deal, horizons, district_preds, last, version, day):
    """Разреженные соты: прогноз района, умноженный на устойчивый разрыв. Метка by_district."""
    districts = _hex_districts(deal)
    rows = []
    for cell, frame in sparse:
        district = districts.get(cell)
        base = everything.get(("district", district))
        if base is None:
            continue
        gap = district_gap(frame, base)
        if gap is None:
            continue
        for h in horizons:
            if (district, h) not in district_preds:
                continue
            pred, half = district_preds[(district, h)]
            spread = math.hypot(half, gap[1])
            value = pred * gap[0]
            rows.append(FactForecast(scope="hex", key=cell, deal_type=deal, target_month=(last + h).to_timestamp().date(), horizon=h,
                                     ppm2_pred=round(value, 2), ppm2_low=round(value * math.exp(-spread), 2),
                                     ppm2_high=round(value * math.exp(spread), 2), model_version=version,
                                     algorithm="district_gap", quality="by_district", created_on=day))
    return rows


def run(day=None):
    return [run_deal(deal, day) for deal in ("sale", "rent")]
