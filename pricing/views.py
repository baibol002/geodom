from django import forms
from django.conf import settings
from django.contrib import messages
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render

from config import charts
from realty import geo
from realty.models import Property
from realty.selectors import clean_qs
from warehouse.models import FactForecast, FactMonthlyPrice, PipelineRun
from warehouse.quality import get_quality

from . import construction, forecasting, registry
from .models import ModelVersion

ALGORITHMS = {"baseline": "Базовая: медиана по району, типу, комнатам", "random_forest": "Random Forest",
              "gradient_boosting": "Gradient Boosting (scikit-learn)", "lightgbm": "LightGBM"}
BLANK = [("", "не указано")]
RUN_STATUS = {"running": "обучение идёт", "success": "завершено успешно", "failed": "завершено с ошибкой"}


class EstimateForm(forms.Form):
    deal = forms.ChoiceField(label="Сделка", choices=Property.DEALS)
    ptype = forms.ChoiceField(label="Тип", choices=Property.TYPES)
    area = forms.FloatField(label="Площадь, м²", min_value=5, max_value=2000)
    rooms = forms.IntegerField(label="Комнаты", min_value=0, max_value=30, required=False)
    floor = forms.IntegerField(label="Этаж", min_value=-2, max_value=100, required=False)
    floors_total = forms.IntegerField(label="Этажей в доме", min_value=1, max_value=100, required=False)
    condition = forms.ChoiceField(label="Ремонт", choices=Property.CONDITIONS, initial="unknown", required=False)
    material = forms.ChoiceField(label="Материал стен", choices=Property.MATERIALS, initial="unknown", required=False)
    series = forms.CharField(label="Серия дома", max_length=60, required=False)
    year_built = forms.IntegerField(label="Год постройки", min_value=1900, max_value=2100, required=False)
    price = forms.FloatField(label="Цена в объявлении, $ (если есть)", min_value=1, required=False)
    lat = forms.FloatField(label="Широта")
    lng = forms.FloatField(label="Долгота")

    def __init__(self, *args, series_choices=None, **kwargs):
        super().__init__(*args, **kwargs)
        if series_choices is not None:
            self.fields["series"].widget = forms.Select(choices=BLANK + [(s, s) for s in series_choices])
        for name in ("area", "rooms", "floor", "floors_total", "year_built", "price", "lat", "lng"):
            self.fields[name].widget.attrs["step"] = "any"

    def clean(self):
        data = super().clean()
        lat, lng = data.get("lat"), data.get("lng")
        if lat is not None and lng is not None and not geo.in_city(lat, lng):
            self.add_error("lat", "Точка вне Бишкека: щёлкните по карте в пределах города.")
        floor, total = data.get("floor"), data.get("floors_total")
        if floor and total and floor > total:
            self.add_error("floor", "Этаж больше числа этажей в доме.")
        return data


def _series_choices():
    return list(clean_qs().exclude(series="").order_by("series").values_list("series", flat=True).distinct())


def estimate(request):
    """FR-08: форма, точка на карте, ответ на той же странице."""
    result, problem, chart = None, "", None
    if request.method == "POST":
        form = EstimateForm(request.POST, series_choices=_series_choices())
        if form.is_valid():
            from .valuation import ValuationError, predict_one  # модель загружается только по запросу
            try:
                result = predict_one(form.cleaned_data)
            except ValuationError as e:
                problem = e.message
    else:
        form = EstimateForm(series_choices=_series_choices(), initial={"deal": "sale", "ptype": "apartment"})
    if result:
        ups = [p for p in result["contributions"] if p[1] > 0]
        downs = [p for p in result["contributions"] if p[1] < 0]
        parts = []
        if ups:
            parts.append(f"сильнее всего поднимает признак «{ups[0][0].lower()}»")
        if downs:
            parts.append(f"сильнее всего опускает «{downs[0][0].lower()}»")
        chart = {"title": "Вклад в оценку, %: " + ", ".join(parts) if parts else "Вклад признаков в оценку, %",
                 "svg": charts.contributions([p[0] for p in result["contributions"]], [round(p[1], 1) for p in result["contributions"]],
                                             unit="%", label="Вклад признаков в оценку"),
                 "rows": [[p[0], f"{charts.num(p[1], 1)}%"] for p in result["contributions"]]}
    return render(request, "pricing/estimate.html", {"form": form, "result": result, "problem": problem, "chart": chart,
                                                     "chart_columns": ["Признак", "Вклад"], "tab": "analyst",
                                                     **_district_view(request, result)})


def _district_view(request, result):
    """Тренд цены района и сравнение районов: медианы цены за м² по объявлениям продажи."""
    from django.db.models import Count
    names = list(clean_qs().filter(deal_type="sale").exclude(district="").values("district")
                 .annotate(n=Count("id")).filter(n__gte=5).order_by("-n").values_list("district", flat=True))
    district = request.GET.get("district") or (result or {}).get("district") or (names[0] if names else "")
    rows = forecasting.fact_rows("district", district, "sale", forecasting.basis_for("sale")) if district else []
    trend = charts.line([{"name": district, "x": [r["month"] for r in rows], "y": [round(r["median"]) for r in rows]}],
                        unit="$/м²", label=f"Цена за м² по месяцам: {district}") if len(rows) >= 2 else None
    medians = []
    for name in names[:14]:
        values = sorted(clean_qs().filter(deal_type="sale", district=name).values_list("price_per_m2", flat=True))
        medians.append((name, values[len(values) // 2]))
    medians.sort(key=lambda p: -p[1])
    compare = charts.ranked([n for n, _ in medians], [round(v) for _, v in medians], unit="$/м²", highlight=district,
                            label="Медиана цены за м² по районам") if medians else None
    return {"districts": names, "district": district, "trend": trend, "trend_months": len(rows), "compare": compare,
            "preliminary": forecasting.basis_for("sale") == "published"}


def _places(deal):
    """Варианты выбора на странице прогноза: город, районы, соты, у которых есть прогноз."""
    districts = sorted(set(FactMonthlyPrice.objects.filter(scope="district", deal_type=deal, property_type="all").values_list("key", flat=True)))
    cells = list(FactForecast.objects.filter(scope="hex", deal_type=deal).values_list("key", flat=True).distinct())
    names = forecasting._hex_districts(deal) if cells else {}
    hexes = sorted(((f"hex:{c}", f"{names.get(c) or 'район не определён'}, сота {c[:9]}") for c in cells), key=lambda x: x[1])
    return [("Город", [(f"city:{settings.CITY_NAME}", settings.CITY_NAME)]),
            ("Районы", [(f"district:{d}", d) for d in districts]), ("Соты", hexes)]


def quality_text(row, version, scope, key):
    """Метка качества человеческими словами."""
    params = (version.params if version else {}) or {}
    if row.quality == "by_district":
        return "Прогноз по району: в соте меньше 10 объявлений в месяц, поэтому взят прогноз района с постоянным разрывом «сота к району»."
    if row.quality == "naive_only":
        return "Только наивный прогноз: модель не обошла его на проверке для этой ячейки, поэтому не опубликована."
    gain = params.get("gains", {}).get(f"{scope}:{key}")
    if row.quality == "beats_naive":
        return f"Лучше наивного прогноза на {charts.num(gain, 1)}% на проверке с горизонтом 3 месяца." if gain is not None else "Лучше наивного прогноза на проверке."
    if row.algorithm == "naive":
        return ("Предварительный, только наивный прогноз: истории мало для проверки, модель не опубликована. "
                "Интервал намеренно широкий.")
    text = "Предварительный: история короткая или восстановлена по датам публикации."
    return f"{text} На проверке лучше наивного на {charts.num(gain, 1)}%." if gain is not None else text


def _rating(version, scope):
    """Таблица рейтинга алгоритмов для выбранного уровня: столбцы по горизонтам."""
    levels = ((version.metrics if version else {}) or {}).get("levels", {}).get(scope)
    if not levels:
        return []
    names = sorted({a for h in levels.values() for a in h})
    picked = (version.params.get("levels", {}).get(scope) or {}).get("algo")
    rows = []
    for name in names:
        cell = lambda h, k: levels.get(f"h{h}", {}).get(name, {}).get(k)
        rows.append({"name": forecasting.ALGO_LABELS.get(name, name), "picked": name == picked, "h1": cell(1, "smape"), "h3": cell(3, "smape"), "h6": cell(6, "smape"),
                     "mase": cell(3, "mase") if cell(3, "mase") is not None else cell(1, "mase"), "coverage": cell(3, "coverage"), "n": cell(3, "n") or cell(1, "n")})
    return sorted(rows, key=lambda r: (r["h3"] is None, r["h3"] if r["h3"] is not None else r["h1"] or 0))


def forecast(request):
    """FR-09: факт и прогноз на 1, 3, 6 месяцев с интервалом и меткой качества."""
    deal = request.GET.get("deal") if request.GET.get("deal") in ("sale", "rent") else "sale"
    place = request.GET.get("place", "")
    scope, _, key = place.partition(":")
    if request.GET.get("scope"):
        scope, key = request.GET.get("scope"), request.GET.get("id", "")
    if scope not in ("city", "district", "hex") or not key:
        scope, key = "city", settings.CITY_NAME
    version = registry.active("forecast", deal) or ModelVersion.objects.filter(kind="forecast", deal_type=deal).first()
    basis = ((version.params if version else {}) or {}).get("basis") or forecasting.basis_for(deal)
    rows = list(FactForecast.objects.filter(scope=scope, key=key, deal_type=deal).order_by("-created_on", "horizon"))
    if rows:
        rows = [r for r in rows if r.created_on == rows[0].created_on]
        version = ModelVersion.objects.filter(version=rows[0].model_version).first() or version
        basis = ((version.params if version else {}) or {}).get("basis") or basis
    fact = forecasting.fact_rows(scope, key, deal, basis)[-24:]
    fact_series = {"name": "Факт", "x": [f["month"] for f in fact], "y": [f["median"] for f in fact]}
    unit = "$/м² в мес" if deal == "rent" else "$/м²"
    lines = [fact_series] if fact else []
    if rows:
        head = fact[-1:]
        x = [f["month"] for f in head] + [r.target_month for r in rows]
        y0 = [f["median"] for f in head]
        lines.append({"name": "Прогноз", "x": x, "y": y0 + [r.ppm2_pred for r in rows], "dashed": True, "color": charts.SERIES[1],
                      "lo": y0 + [r.ppm2_low for r in rows], "hi": y0 + [r.ppm2_high for r in rows]})
    chart_rows = [[f["month"].strftime("%m.%Y"), "факт", charts.num(f["median"], 1), "", "", f["count"]] for f in fact]
    chart_rows += [[r.target_month.strftime("%m.%Y"), f"прогноз на {r.horizon} мес.", charts.num(r.ppm2_pred, 1), charts.num(r.ppm2_low, 1), charts.num(r.ppm2_high, 1), ""] for r in rows]
    title = "Истории хватает только для факта"
    if rows:
        far = rows[-1]
        title = (f"Через {far.horizon} мес. медиана около {charts.num(far.ppm2_pred)} {unit}, "
                 f"интервал {charts.num(far.ppm2_low)}–{charts.num(far.ppm2_high)}")
    place_name = {"city": key, "district": key}.get(scope, f"сота {key[:9]}")
    return render(request, "pricing/forecast.html", {
        "deal": deal, "scope": scope, "key": key, "place": f"{scope}:{key}", "place_name": place_name, "places": _places(deal), "rows": rows, "fact": fact,
        "svg": charts.line(lines, unit=unit, label="Факт и прогноз медианы цены за м²") if lines else None, "chart_title": title, "chart_rows": chart_rows,
        "chart_columns": ["Месяц", "Что это", f"Значение, {unit}", "Нижняя граница", "Верхняя граница", "Объявлений"],
        "basis": basis, "version": version, "quality": quality_text(rows[0], version, scope, key) if rows else "", "unit": unit,
        "rating": _rating(version, scope), "algorithm": forecasting.ALGO_LABELS.get(rows[0].algorithm, rows[0].algorithm) if rows else "",
        "gain": ((version.metrics if version else {}) or {}).get("city_gain_h3_pct"), "target": forecasting.TARGET_GAIN,
        "reason": _no_forecast_reason(scope, fact, version) if not rows else "", "deal_name": dict(Property.DEALS)[deal].lower(),
        "demo_history": ((version.params if version else {}) or {}).get("demo")})


def _no_forecast_reason(scope, fact, version):
    params = (version.params if version else {}) or {}
    if not version:
        return "Прогноз ещё не считался: нужен запуск шага forecast."
    if scope == "hex" and params.get("short"):
        return f"При истории короче {forecasting.SHORT} месяцев прогноз строится только для города и районов; сейчас месяцев: {params.get('months')}."
    if len(fact) < forecasting.MIN_TRAIN:
        return (f"Месяцев с 5 и более объявлениями: {len(fact)}, а нужно не меньше {forecasting.MIN_TRAIN}. "
                "Такого ряда мало даже для наивного прогноза.")
    return "Ряд прервался: последние месяцы без достаточного числа объявлений, поэтому прогноз не строится."


def _algo_rows(table):
    return [{"name": ALGORITHMS.get(name, name), **part} for name, part in (table or {}).items()]


def _valuation_block(version):
    metrics = version.metrics or {}
    block = {"v": version, "deal": dict(Property.DEALS).get(version.deal_type, ""), "unit": "$/м² в мес" if version.deal_type == "rent" else "$/м²",
             "skipped": metrics.get("skipped"), "algorithms": _algo_rows(metrics.get("algorithms")), "apartments": _algo_rows(metrics.get("apartments")),
             "random": _algo_rows(metrics.get("random_split")), "note": metrics.get("split_note"), "sanity": metrics.get("sanity"), "latlng": metrics.get("latlng_variant"),
             "external": metrics.get("external"), "target": metrics.get("target_mape"), "metrics": metrics}
    if block["algorithms"]:
        light, base = metrics["algorithms"]["lightgbm"], metrics["algorithms"]["baseline"]
        block["gain"] = (base["mape"] - light["mape"]) / base["mape"] * 100
        block["light"], block["base"] = light, base
        block["flat"] = (metrics.get("apartments") or {}).get("lightgbm")
    if version.importances:
        top = version.importances[:12]
        block["importance_svg"] = charts.ranked([x[0] for x in top], [x[1] for x in top], unit="%", label="Важность признаков")
        block["importance_title"] = f"Сильнее всего оценка зависит от признака «{top[0][0].lower()}»"
        block["importance_rows"] = [[x[0], f"{charts.num(x[1], 1)}%"] for x in version.importances]
    holdout = (version.params or {}).get("holdout")
    if holdout:
        block["scatter_svg"] = charts.scatter([p[0] for p in holdout], [p[1] for p in holdout], label="Цена объявления и оценка модели")
        block["scatter_rows"] = [[charts.num(p[0]), charts.num(p[1])] for p in holdout[:50]]
    return block


def _drift_state():
    quality = get_quality()
    if not quality:
        return {"state": "none"}
    statuses = {part.get("status") for by_deal in (quality.get("drift") or {}).values() for part in by_deal.values()}
    if quality.get("drift_detected"):
        return {"state": "drift", "date": quality.get("date")}
    return {"state": "few" if statuses <= {"мало данных"} else "ok", "date": quality.get("date")}


def models_page(request):
    """FR-13: версии, сравнение с базовой, важность признаков, деление по времени и случайное, переобучение."""
    if request.method == "POST":
        if not request.user.is_staff:
            return HttpResponseForbidden("Переобучение доступно только администратору.")
        if registry.running():
            messages.warning(request, "Обучение уже идёт: дождитесь окончания.")
        else:
            registry.start_training("all")
            messages.success(request, "Обучение запущено в фоне. Обновите страницу, чтобы увидеть статус.")
        return redirect("models")
    versions = list(ModelVersion.objects.order_by("kind", "deal_type", "-trained_at"))
    valuation, forecasts = [], []
    for kind, target in (("valuation", valuation), ("forecast", forecasts)):
        for deal, _ in Property.DEALS:
            same = [v for v in versions if v.kind == kind and v.deal_type == deal]
            row = next((v for v in same if v.status == "active"), same[0] if same else None)
            if row and kind == "valuation":
                target.append(_valuation_block(row))
            elif row:
                params = row.params or {}
                target.append({"v": row, "deal": dict(Property.DEALS)[deal], "rating": _rating(row, "city"), "gain": (row.metrics or {}).get("city_gain_h3_pct"),
                               "points": (row.metrics or {}).get("city_points_h3"), "months": params.get("months"), "basis": params.get("basis"),
                               "target": forecasting.TARGET_GAIN, "skipped": (row.metrics or {}).get("skipped")})
    last = PipelineRun.objects.filter(dag="manual_train").order_by("-started_at").first()
    return render(request, "pricing/models.html", {
        "importance_columns": ["Признак", "Доля вклада"], "scatter_columns": ["Цена объявления, за м²", "Оценка модели, за м²"],
        "versions": versions, "valuation": valuation, "forecasts": forecasts, "drift": _drift_state(), "run": last,
        "run_status": RUN_STATUS.get(last.status, last.status) if last else "", "running": registry.running() is not None})


class BuildForm(forms.Form):
    area = forms.FloatField(label="Площадь дома, м²", min_value=30, max_value=1000, initial=120)
    floors = forms.TypedChoiceField(label="Этажей", choices=[(1, "1"), (2, "2"), (3, "3")], coerce=int, initial=2)
    wall = forms.ChoiceField(label="Стены", choices=[(k, v["label"]) for k, v in construction.WALLS.items()])
    condition = forms.ChoiceField(label="Готовый дом для сравнения", initial="good",
                                  choices=[("pso", "под самоотделку"), ("good", "с ремонтом"), ("euro", "евроремонт")])
    land = forms.FloatField(label="Участок, сом", required=False, min_value=0)
    lat = forms.FloatField(required=False, widget=forms.HiddenInput)
    lng = forms.FloatField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for key, name in construction.EXTRAS:
            self.fields[key] = forms.FloatField(label=f"{name}, сом", required=False, min_value=0)

    def extras(self):
        return {key: self.cleaned_data.get(key) for key, _ in construction.EXTRAS}


def _ready_house(data, rate):
    """Сколько по оценке модели стоит готовый дом такой площади в этом месте, в сомах. None, если оценить нельзя."""
    if data.get("lat") is None or data.get("lng") is None:
        return None, "Поставьте точку на карте, чтобы сравнить с ценой готового дома в этом месте."
    from .valuation import ValuationError, predict_one
    try:
        r = predict_one({"deal": "sale", "ptype": "house", "area": data["area"], "floors_total": data["floors"],
                         "lat": data["lat"], "lng": data["lng"], "condition": data["condition"], "material": data["wall"]})
    except ValuationError as e:
        return None, e.message
    return {"total": r["total"] * rate, "low": r["total_low"] * rate, "high": r["total_high"] * rate, "ppm2": r["ppm2"],
            "version": r["version"]}, ""


def build(request):
    """Стоимость строительства дома и сравнение с ценой готового дома по модели оценки."""
    from realty.validator import usd_rate
    from django.utils import timezone
    form = BuildForm(request.POST or None)
    context = {"form": form, "assumptions": construction.ASSUMPTIONS, "benchmarks": construction.BENCHMARKS,
               "prices": construction.prices(), "houses": clean_qs().filter(deal_type="sale", property_type="house").count()}
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        rate = usd_rate(timezone.localdate())
        est = construction.estimate(data["area"], data["floors"], data["wall"], form.extras())
        land = data.get("land") or 0
        ready, problem = _ready_house(data, rate)
        top = est["lines"][:9]
        chart = charts.ranked([r["name"] for r in top], [(r["low"] + r["high"]) / 2 for r in top], unit="сом",
                              ranges=[(r["low"], r["high"]) for r in top], label="Из чего складывается цена")
        build_low, build_high = est["low"] + land, est["high"] + land
        verdict = None
        if ready and not est["missing"] and not est["not_given"] and land:
            gap = ((build_low + build_high) / 2 / ready["total"] - 1) * 100
            verdict = {"gap": abs(gap), "cheaper": gap < 0}
        context.update(est=est, land=land, rate=rate, ready=ready, problem=problem, chart=chart, verdict=verdict,
                       build_low=build_low, build_high=build_high,
                       per_m2=[(name, value, (est["per_m2_low"] + est["per_m2_high"]) / 2 / value * 100 - 100, src, url)
                               for name, value, src, url in construction.BENCHMARKS])
    return render(request, "pricing/build.html", context)
