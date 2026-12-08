"""Who must pass the TOTP step (spec §6)."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

User = get_user_model()
PWD = "a-long-enough-password"


def _login(email: str) -> Any:
    return APIClient().post(
        "/api/v1/auth/login/", {"email": email, "password": PWD}, format="json"
    )


@pytest.mark.django_db
def test_unconfirmed_email_cannot_login() -> None:
    User.objects.create_user("new@x.be", PWD)
    resp = _login("new@x.be")
    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_credentials"


@pytest.mark.django_db
def test_wrong_password_same_answer_as_unconfirmed() -> None:
    User.objects.create_user("p@x.be", PWD, email_confirmed=True)
    resp = APIClient().post(
        "/api/v1/auth/login/",
        {"email": "p@x.be", "password": "wrong-password-123"},
        format="json",
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_credentials"


@pytest.mark.django_db
def test_player_without_membership_logs_in_without_mfa() -> None:
    User.objects.create_user("player@x.be", PWD, email_confirmed=True)
    resp = _login("PLAYER@x.be")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert "access" in body and "mfa_token" not in body
    assert body["user"]["email"] == "player@x.be"


@pytest.mark.django_db
def test_superuser_must_enrol_mfa() -> None:
    User.objects.create_superuser("root@x.be", PWD)
    body = _login("root@x.be").json()
    assert body.get("mfa_setup_required") is True
    assert "access" not in body
