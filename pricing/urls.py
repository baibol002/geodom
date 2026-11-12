from django.urls import path

from config.access import admin_required, pro_required
from config.pagecache import for_guests

from . import views

urlpatterns = [
    path("ai/", views.estimate, name="ai"),
    path("estimate/", views.estimate, name="estimate"),
    path("build/", pro_required(views.build), name="build"),
    path("forecast/", for_guests(pro_required(views.forecast)), name="forecast"),
    path("models/", admin_required(views.models_page), name="models"),
]
