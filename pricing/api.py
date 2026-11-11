from django.conf import settings
from django.core.management import get_commands
from django.urls import path
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from config.api import error
from warehouse.models import FactForecast

from . import forecasting, registry
from .models import ModelVersion
from .views import EstimateForm, quality_text

NOTE = "оценка модели, не гарантия цены"


class CsrfSession(SessionAuthentication):
    """DRF проверяет CSRF только у вошедших, а раздел 14 ТЗ требует защиты всех POST: проверяем и у анонимов."""

    def authenticate(self, request):
        self.enforce_csrf(request)
        return super().authenticate(request)


class Predict(APIView):
    authentication_classes = [CsrfSession]

    def post(self, request):
        form = EstimateForm(request.data)
        if not form.is_valid():
            field, problems = next(iter(form.errors.items()))
            return error("bad_request", f"{field}: {problems[0]}")
        from .valuation import ValuationError, predict_one  # модель загружается только по запросу
        try:
            r = predict_one(form.cleaned_data)
        except ValuationError as e:
            return error(e.code, e.message, 409)
        median = r["hex_median"]
        enough = median and median["count"] >= 5
        return Response({
            "ppm2": round(r["ppm2"], 2), "total": round(r["total"], 2), "interval": {
                "level": 80, "ppm2_low": round(r["low"], 2), "ppm2_high": round(r["high"], 2),
                "total_low": round(r["total_low"], 2), "total_high": round(r["total_high"], 2)},
            "contributions": [{"feature": name, "percent": round(value, 2)} for name, value in r["contributions"]],
            "hex": r["hex"], "hex_median": round(median["median"], 2) if enough else None, "hex_count": median["count"] if median else 0,
            "deviation_pct": round(r["diff_pct"], 2) if r["diff_pct"] is not None else None, "version": r["version"], "note": NOTE})


class Forecast(APIView):
    def get(self, request):
        scope = request.query_params.get("scope", "city")
        if scope not in ("city", "district", "hex"):
            return error("bad_scope", "scope должен быть city, district или hex.")
        key = request.query_params.get("id") or (settings.CITY_NAME if scope == "city" else "")
        if not key:
            return error("no_id", "Для района и соты нужен параметр id.")
        horizon = request.query_params.get("horizon")
        if horizon and horizon not in ("1", "3", "6"):
            return error("bad_horizon", "horizon должен быть 1, 3 или 6.")
        deal = request.query_params.get("deal", "sale")
        if deal not in ("sale", "rent"):
            return error("bad_deal", "deal должен быть sale или rent.")
        version = registry.active("forecast", deal) or ModelVersion.objects.filter(kind="forecast", deal_type=deal).first()
        rows = list(FactForecast.objects.filter(scope=scope, key=key, deal_type=deal).order_by("-created_on", "horizon"))
        rows = [r for r in rows if r.created_on == rows[0].created_on]
        if rows:
            version = ModelVersion.objects.filter(version=rows[0].model_version).first() or version
        basis = ((version.params if version else {}) or {}).get("basis") or forecasting.basis_for(deal)
        fact = forecasting.fact_rows(scope, key, deal, basis)
        if not fact and not rows:
            return error("not_found", "Для этой ячейки нет ни ряда, ни прогноза.", 404)
        shown = [r for r in rows if not horizon or r.horizon == int(horizon)]
        return Response({
            "scope": scope, "id": key, "deal": deal, "basis": basis,
            "fact": [{"month": f["month"].isoformat(), "median_ppm2": round(f["median"], 2), "count": f["count"]} for f in fact],
            "forecast": [{"month": r.target_month.isoformat(), "horizon": r.horizon, "ppm2": r.ppm2_pred, "ppm2_low": r.ppm2_low,
                          "ppm2_high": r.ppm2_high, "algorithm": r.algorithm} for r in shown],
            "quality": rows[0].quality if rows else None, "quality_text": quality_text(rows[0], version, scope, key) if rows else None,
            "version": rows[0].model_version if rows else None, "note": NOTE})


class Models(APIView):
    def get(self, request):
        return Response([{
            "version": v.version, "kind": v.kind, "deal": v.deal_type, "algorithm": v.algorithm, "status": v.status, "metrics": v.metrics,
            "importances": v.importances, "data_version": v.data_version, "trained_at": v.trained_at.isoformat(), "notes": v.notes,
            "mlflow_run_id": v.mlflow_run_id} for v in ModelVersion.objects.all()])


class Train(APIView):
    authentication_classes = [CsrfSession]
    permission_classes = [IsAdminUser]

    def post(self, request):
        model = request.data.get("model", "all")
        if model not in registry.TRAIN_COMMANDS:
            return error("bad_model", "model должен быть valuation, forecast, chat или all.")
        missing = [c for c in registry.TRAIN_COMMANDS[model] if c not in get_commands()]
        if missing:
            return error("no_command", f"Команда {missing[0]} ещё не установлена.")
        if registry.running():
            return error("already_running", "Обучение уже идёт: дождитесь окончания.", 409)
        run = registry.start_training(model)
        return Response({"run_id": run.pk, "status": run.status}, status=202)


urlpatterns = [
    path("predict/", Predict.as_view()),
    path("forecast/", Forecast.as_view()),
    path("models/", Models.as_view()),
    path("admin/train/", Train.as_view()),
]
