from django.urls import path

from config.pagecache import for_guests

from . import views

urlpatterns = [
    path("ai/", views.estimate, name="ai"),
    path("estimate/", views.estimate, name="estimate"),
    path("build/", views.build, name="build"),
    path("forecast/", for_guests(views.forecast), name="forecast"),
    path("models/", for_guests(views.models_page), name="models"),
]
