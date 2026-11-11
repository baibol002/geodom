from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from . import tiles

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/login/", auth_views.LoginView.as_view(), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("tiles/<int:z>/<int:x>/<int:y>.png", tiles.tile, name="tile"),
    path("api/", include("config.api_urls")),
    path("", include("realty.urls")),
    path("", include("warehouse.urls")),
    path("", include("pricing.urls")),
    path("", include("assistant.urls")),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
