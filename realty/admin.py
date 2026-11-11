from django.apps import apps
from django.contrib import admin

from .models import District, GeoCache, Landmark, ListingFix, Property, RejectedListing, ReviewItem

admin.site.site_header = "GeoDom: управление"
admin.site.site_title = "GeoDom"
admin.site.index_title = "Данные и справочники"
for _app, _name in (("realty", "Объявления и справочники"), ("warehouse", "Хранилище"), ("pricing", "Модели"), ("assistant", "Чат")):
    apps.get_app_config(_app).verbose_name = _name


@admin.register(ListingFix)
class ListingFixAdmin(admin.ModelAdmin):
    list_display = ("source", "external_id", "street", "house", "lat", "lng", "created_by", "created_at")
    list_filter = ("source",)
    search_fields = ("external_id", "street")


@admin.register(Property)
class PropertyAdmin(admin.ModelAdmin):
    list_display = ("id", "source", "deal_type", "property_type", "address", "district", "rooms", "area", "price_usd",
                    "price_per_m2", "geo_precision", "geo_suspect", "is_outlier", "is_active", "last_seen_at")
    list_filter = ("source", "deal_type", "property_type", "geo_precision", "geo_source", "geo_suspect", "is_outlier",
                   "is_active", "condition", "material", "district")
    search_fields = ("external_id", "address", "street", "district", "complex_name", "builder", "title")
    raw_id_fields = ("duplicate_of",)
    readonly_fields = ("phone_hash", "fingerprint", "first_seen_at", "updated_at")
    list_per_page = 50


@admin.register(RejectedListing)
class RejectedListingAdmin(admin.ModelAdmin):
    list_display = ("seen_on", "source", "external_id", "reason", "detail", "address_raw")
    list_filter = ("reason", "source", "seen_on")
    search_fields = ("external_id", "address_raw", "detail")
    date_hierarchy = "seen_on"
    list_per_page = 50


@admin.register(ReviewItem)
class ReviewItemAdmin(admin.ModelAdmin):
    list_display = ("id", "kind", "status", "key", "property", "other", "decided_by", "decided_at", "created_at")
    list_filter = ("kind", "status")
    search_fields = ("key",)
    raw_id_fields = ("property", "other")
    list_per_page = 50


@admin.register(District)
class DistrictAdmin(admin.ModelAdmin):
    list_display = ("name", "city", "aliases", "lat", "lng")
    list_filter = ("city",)
    search_fields = ("name",)


@admin.register(Landmark)
class LandmarkAdmin(admin.ModelAdmin):
    list_display = ("name", "aliases", "lat", "lng", "verified")
    list_filter = ("verified",)
    search_fields = ("name",)


@admin.register(GeoCache)
class GeoCacheAdmin(admin.ModelAdmin):
    list_display = ("query", "found", "precision", "lat", "lng", "created_at")
    list_filter = ("found", "precision")
    search_fields = ("query",)
