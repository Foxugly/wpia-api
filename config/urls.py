from django.conf import settings
from django.urls import include, path

from config.health import health

urlpatterns = [
    path("health/", health, name="health"),
    path("api/v1/auth/", include("apps.api_auth.urls")),
    path("api/v1/auth/", include("apps.accounts.urls")),
    path("api/v1/", include("apps.api.urls")),
]

if settings.DEBUG and "django.contrib.admin" in settings.INSTALLED_APPS:
    from django.contrib import admin

    urlpatterns += [path("admin/", admin.site.urls)]
