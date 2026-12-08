from django.urls import path

from apps.api.views import admin_users

urlpatterns = [
    path("admin/users/", admin_users.AccountListView.as_view()),
    path("admin/users/<int:user_id>/", admin_users.AccountDetailView.as_view()),
]
