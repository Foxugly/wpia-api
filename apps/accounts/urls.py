from django.urls import path

from apps.accounts import views

urlpatterns = [
    path("me/delete/", views.DeleteAccountView.as_view()),
    path("register/", views.RegisterView.as_view()),
    path("invite/accept/", views.InviteAcceptView.as_view()),
    path("password/reset/", views.PasswordResetView.as_view()),
    path("password/reset/confirm/", views.PasswordResetConfirmView.as_view()),
]
