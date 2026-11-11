from django.urls import path

from config.pagecache import for_guests

from . import views

urlpatterns = [
    path("market/", for_guests(views.market), name="market"),
    path("market/districts/", for_guests(views.market_districts), name="market_districts"),
    path("market/premiums/", for_guests(views.market_premiums), name="market_premiums"),
    path("market/dynamics/", for_guests(views.market_dynamics), name="market_dynamics"),
    path("market/construction/", for_guests(views.market_construction), name="market_construction"),
    path("market/compare/", for_guests(views.market_compare), name="market_compare"),
    path("quality/", for_guests(views.quality), name="quality"),
    path("quality/queue/", views.queue, name="queue"),
    path("reports/", for_guests(views.reports), name="reports"),
    path("reports/<slug:slug>/", for_guests(views.report), name="report"),
]
