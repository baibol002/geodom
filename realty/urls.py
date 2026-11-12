from django.urls import path

from config.pagecache import for_guests

from . import staff_views, user_views, views

urlpatterns = [
    path("accounts/signup/", user_views.signup, name="signup"),
    path("pro/", user_views.pro, name="pro"),
    path("prices/", for_guests(views.prices), name="prices"),
    path("staff/pro/<int:pk>/", staff_views.pro_grant, name="staff_pro_grant"),
    path("my/", user_views.my_listings, name="my_listings"),
    path("my/add/", user_views.listing_add, name="listing_add"),
    path("my/<int:pk>/edit/", user_views.listing_edit, name="listing_edit"),
    path("my/<int:pk>/delete/", user_views.listing_delete, name="listing_delete"),
    path("staff/", staff_views.panel, name="staff"),
    path("staff/refresh/", staff_views.refresh, name="staff_refresh"),
    path("staff/add/", staff_views.add, name="staff_add"),
    path("staff/rejected/", staff_views.rejected, name="staff_rejected"),
    path("staff/rejected/<int:pk>/", staff_views.fix, name="staff_fix"),
    path("staff/import/", staff_views.table, name="staff_import"),
    path("staff/import/template.csv", staff_views.template, name="staff_template"),
    path("staff/series/", staff_views.series, name="staff_series"),
    path("", for_guests(views.home), name="home"),
    path("map/", for_guests(views.map_page), name="map"),
    path("listings/", for_guests(views.listings), name="listings"),
    path("listings/<int:pk>/", for_guests(views.listing), name="listing"),
    path("listings/<int:pk>/move/", views.listing_move, name="listing_move"),
    path("compare/", views.listing_compare, name="listing_compare"),
    path("compare/<int:pk>/", views.compare_toggle, name="compare_toggle"),
    path("favorites/", views.favorites, name="favorites"),
    path("favorites/<int:pk>/", views.favorite_toggle, name="favorite_toggle"),
    path("searches/", views.search_save, name="search_save"),
    path("searches/<int:pk>/delete/", views.search_delete, name="search_delete"),
]
