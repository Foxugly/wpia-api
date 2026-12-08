from __future__ import annotations

from typing import Any

import pytest
from rest_framework.test import APIClient

from tests.mfa_helpers import enroll, login


@pytest.mark.django_db
def test_login_returns_jwt_pair_after_the_totp_step(api_user: object) -> None:
    client = APIClient()
    secret = enroll(api_user)

    response = login(
        client, {"email": "admin@example.test", "password": "fleet-password"}, secret
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["access"]
    assert payload["refresh"]
    assert "token" not in payload
    assert payload["user"]["email"] == "admin@example.test"


@pytest.mark.django_db
def test_me_requires_authentication() -> None:
    assert APIClient().get("/api/v1/auth/me/").status_code == 401


@pytest.mark.django_db
def test_drf_token_scheme_is_gone(api_user: Any) -> None:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Token 0123456789abcdef")

    assert client.get("/api/v1/auth/me/").status_code == 401


def test_default_permission_and_authentication() -> None:
    from rest_framework.settings import api_settings

    assert [c.__name__ for c in api_settings.DEFAULT_PERMISSION_CLASSES] == [
        "IsAuthenticated"
    ]
    assert [c.__name__ for c in api_settings.DEFAULT_AUTHENTICATION_CLASSES] == [
        "JWTAuthentication"
    ]


@pytest.mark.django_db
def test_health_stays_public() -> None:
    assert APIClient().get("/health/").status_code == 200
