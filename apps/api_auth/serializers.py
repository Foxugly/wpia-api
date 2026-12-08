from __future__ import annotations

from typing import Any

from django.contrib.auth import authenticate, get_user_model
from rest_framework import serializers


class LoginSerializer(serializers.Serializer[dict[str, Any]]):
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(max_length=128, trim_whitespace=False)
    #: Cookie mode only: a persistent cookie instead of a browser-session one.
    remember_me = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        request = self.context.get("request")
        user = authenticate(
            request=request,
            email=attrs["email"].strip().lower(),
            password=attrs["password"],
        )
        # Unconfirmed email = same answer as a wrong password (no enumeration).
        if user is None or not user.is_active or not user.email_confirmed:
            raise serializers.ValidationError("Invalid credentials")
        attrs["user"] = user
        return attrs


class UserSerializer(serializers.ModelSerializer[Any]):
    mfa_enabled = serializers.SerializerMethodField()

    class Meta:
        model = get_user_model()
        fields = [
            "id",
            "email",
            "first_name",
            "last_name",
            "ui_language",
            "is_superuser",
            "mfa_enabled",
        ]
        read_only_fields = [
            "id",
            "email",
            "is_superuser",
            "mfa_enabled",
        ]

    def get_mfa_enabled(self, user: Any) -> bool:
        from apps.api_auth.mfa import is_enabled

        return is_enabled(user)


class MfaTokenSerializer(serializers.Serializer[dict[str, Any]]):
    mfa_token = serializers.CharField(max_length=512, trim_whitespace=True)


class MfaCodeSerializer(MfaTokenSerializer):
    #: A 6-digit TOTP code or a recovery code (`XXXXX-XXXXX`).
    code = serializers.CharField(max_length=32, trim_whitespace=True)


class ErrorSerializer(serializers.Serializer[dict[str, Any]]):
    code = serializers.CharField()
    detail = serializers.CharField()


class LoginResponseSerializer(serializers.Serializer[dict[str, Any]]):
    """Password step. Users who need a second factor (`policy.mfa_required`)
    get exactly one of the two flags (always `true`) and an `mfa_token`; the
    others get the token pair directly (`access`, `refresh`, `user`)."""

    mfa_required = serializers.BooleanField(required=False)
    mfa_setup_required = serializers.BooleanField(required=False)
    mfa_token = serializers.CharField(required=False)
    access = serializers.CharField(required=False)
    refresh = serializers.CharField(required=False)
    user = UserSerializer(required=False)


class MfaSetupResponseSerializer(serializers.Serializer[dict[str, Any]]):
    otpauth_uri = serializers.CharField()
    secret = serializers.CharField()
    qr_svg = serializers.CharField(help_text="SVG as a `data:` URI.")


class TokenResponseSerializer(serializers.Serializer[dict[str, Any]]):
    access = serializers.CharField()
    refresh = serializers.CharField(
        required=False, help_text="Omitted in cookie mode (HttpOnly cookie)."
    )
    user = UserSerializer()
    recovery_codes = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Only on MFA enrolment confirmation.",
    )


class TokenRefreshResponseSerializer(serializers.Serializer[dict[str, Any]]):
    access = serializers.CharField()
    refresh = serializers.CharField(
        required=False, help_text="Omitted in cookie mode (HttpOnly cookie)."
    )


class MeResponseSerializer(serializers.Serializer[dict[str, Any]]):
    user = UserSerializer()


class RefreshRequestSerializer(serializers.Serializer[dict[str, Any]]):
    refresh = serializers.CharField(
        required=False, help_text="Body mode; cookie mode reads the cookie."
    )
