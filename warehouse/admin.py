from django.contrib import admin

from .models import PipelineRun, QualityDaily


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PipelineRun)
class PipelineRunAdmin(ReadOnlyAdmin):
    list_display = ("dag", "task", "source", "run_date", "status", "rows", "started_at", "finished_at")
    list_filter = ("status", "dag", "source")
    search_fields = ("message",)
    date_hierarchy = "run_date"


@admin.register(QualityDaily)
class QualityDailyAdmin(ReadOnlyAdmin):
    list_display = ("date",)
    date_hierarchy = "date"
