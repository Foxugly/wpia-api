from __future__ import annotations

from typing import Any

from rest_framework import serializers

from apps.accounts.models import UI_LANGUAGES


class EmailSerializer(serializers.Serializer[dict[str, Any]]):
    email = serializers.EmailField(max_length=254)
    turnstile_token = serializers.CharField(
        max_length=4096, required=False, allow_blank=True, write_only=True
    )


class RegisterSerializer(EmailSerializer):
    ui_language = serializers.ChoiceField(choices=UI_LANGUAGES, default="fr")


class SetPasswordSerializer(serializers.Serializer[dict[str, Any]]):
    key = serializers.CharField(max_length=256)
    new_password = serializers.CharField(
        max_length=128, trim_whitespace=False, write_only=True
    )


class DeleteAccountSerializer(serializers.Serializer[dict[str, Any]]):
    current_password = serializers.CharField(max_length=128, trim_whitespace=False)


class DetailSerializer(serializers.Serializer[dict[str, Any]]):
    detail = serializers.CharField()
