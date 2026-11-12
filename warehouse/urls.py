from django.urls import path

from config.access import admin_required, pro_required
from config.pagecache import for_guests

from . import views

urlpatterns = [
    path("market/", for_guests(pro_required(views.market)), name="market"),
    path("market/districts/", for_guests(pro_required(views.market_districts)), name="market_districts"),
    path("market/premiums/", for_guests(pro_required(views.market_premiums)), name="market_premiums"),
    path("market/dynamics/", for_guests(pro_required(views.market_dynamics)), name="market_dynamics"),
    path("market/construction/", for_guests(pro_required(views.market_construction)), name="market_construction"),
    path("market/compare/", for_guests(pro_required(views.market_compare)), name="market_compare"),
    path("quality/", admin_required(views.quality), name="quality"),
    path("quality/queue/", admin_required(views.queue), name="queue"),
    path("reports/", for_guests(pro_required(views.reports)), name="reports"),
    path("reports/<slug:slug>/", for_guests(pro_required(views.report)), name="report"),
]
