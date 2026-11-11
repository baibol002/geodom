from django.urls import include, path

urlpatterns = [
    path("", include("realty.api")),
    path("", include("warehouse.api")),
    path("", include("pricing.api")),
    path("", include("assistant.api")),
]
