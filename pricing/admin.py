from django.contrib import admin

from .models import BuildPrice, ModelVersion


@admin.register(ModelVersion)
class ModelVersionAdmin(admin.ModelAdmin):
    list_display = ("version", "kind", "deal_type", "algorithm", "status", "data_version", "trained_at")
    list_filter = ("kind", "deal_type", "status")
    search_fields = ("version", "notes")
    readonly_fields = ("metrics", "params", "importances", "artifact", "mlflow_run_id", "trained_at")


@admin.register(BuildPrice)
class BuildPriceAdmin(admin.ModelAdmin):
    list_display = ("name", "unit", "low", "high", "source", "as_of")
    list_editable = ("low", "high", "as_of")
