"""Account flows without allauth (OPERATIONS.md 3.16).

Registration and the password-reset request answer the same whether or not the
account exists. Both are behind Turnstile and the per-IP mail throttle.
"""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, response, status
from rest_framework.request import Request
from rest_framework.views import APIView

from apps.accounts import emails
from apps.accounts.email_tokens import (
    default_token_generator,
    invitation_token_generator,
    parse_key,
    token_is_valid,
)
from apps.accounts.serializers import (
    DeleteAccountSerializer,
    DetailSerializer,
    EmailSerializer,
    RegisterSerializer,
    SetPasswordSerializer,
)
from apps.accounts.services import delete_account, register
from apps.accounts.throttles import DeleteRateThrottle, EmailRateThrottle
from apps.accounts.turnstile import remote_ip, turnstile_enabled, verify_turnstile_token
from apps.api.errors import ServiceError
from apps.api_auth.serializers import ErrorSerializer


class _Anonymous(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes: list[type[Any]] = []
    throttle_classes = [EmailRateThrottle]


def _human(request: Request, data: dict[str, Any]) -> None:
    token = data.get("turnstile_token", "")
    if turnstile_enabled() and not verify_turnstile_token(token, remote_ip(request)):
        raise ServiceError("captcha_failed", "The anti-robot check failed.")


class RegisterView(_Anonymous):
    @extend_schema(
        operation_id="auth_register",
        request=RegisterSerializer,
        responses={200: DetailSerializer, 400: ErrorSerializer},
    )
    def post(self, request: Request) -> response.Response:
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _human(request, data)
        register(data["email"], data["ui_language"])
        return response.Response({"detail": "Check your mailbox to continue."})


class PasswordResetView(_Anonymous):
    @extend_schema(
        operation_id="auth_password_reset",
        request=EmailSerializer,
        responses={200: DetailSerializer},
    )
    def post(self, request: Request) -> response.Response:
        serializer = EmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        _human(request, data)
        user = (
            get_user_model()
            .objects.filter(email=data["email"].strip().lower(), is_active=True)
            .first()
        )
        if user is not None:
            emails.send_password_reset(user)
        return response.Response(
            {"detail": "If an account exists, a reset link was sent."}
        )


class _SetPasswordView(_Anonymous):
    """A mailed key proves control of the mailbox: set the password, confirm it."""

    generator: Any = default_token_generator

    def set_password(self, request: Request) -> response.Response:
        serializer = SetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        parsed = parse_key(serializer.validated_data["key"])
        if (
            parsed is None
            or not token_is_valid(*parsed, generator=self.generator)
            or not parsed[0].is_active
        ):
            raise ServiceError("invalid_key", "This link is invalid or has expired.")
        user = parsed[0]
        password = serializer.validated_data["new_password"]
        try:
            validate_password(password, user=user)
        except DjangoValidationError as exc:
            # A coded error, not non_field_errors: the SPA maps the code.
            raise ServiceError("invalid_password", " ".join(exc.messages)) from exc
        user.set_password(password)
        user.email_confirmed = True
        # The pre_save receiver (api_auth.sessions) revokes every refresh token.
        user.save(update_fields=["password", "email_confirmed"])
        return response.Response({"detail": "Password changed."})


class PasswordResetConfirmView(_SetPasswordView):
    @extend_schema(
        operation_id="auth_password_reset_confirm",
        request=SetPasswordSerializer,
        responses={200: DetailSerializer, 400: ErrorSerializer},
    )
    def post(self, request: Request) -> response.Response:
        return self.set_password(request)


class InviteAcceptView(_SetPasswordView):
    generator = invitation_token_generator

    @extend_schema(
        operation_id="auth_invite_accept",
        request=SetPasswordSerializer,
        responses={200: DetailSerializer, 400: ErrorSerializer},
    )
    def post(self, request: Request) -> response.Response:
        return self.set_password(request)


class DeleteAccountView(APIView):
    throttle_classes = [DeleteRateThrottle]

    @extend_schema(
        operation_id="auth_me_delete",
        request=DeleteAccountSerializer,
        responses={204: None, 400: ErrorSerializer},
    )
    def post(self, request: Request) -> response.Response:
        serializer = DeleteAccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        delete_account(request.user, serializer.validated_data["current_password"])
        return response.Response(status=status.HTTP_204_NO_CONTENT)
