"""Tokens say whether the second factor was passed (security review 2026-12-06)."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.api_auth import mfa
from tests.mfa_helpers import enroll, login

PWD = "a-long-enough-password"


@pytest.mark.django_db
def test_tokens_minted_after_totp_carry_the_mfa_claim() -> None:
    user = get_user_model().objects.create_superuser("s@x.be", PWD)
    body = login(APIClient(), {"email": "s@x.be", "password": PWD}, enroll(user)).json()
    assert AccessToken(body["access"])["mfa"] is True
    refreshed = APIClient().post(
        "/api/v1/auth/refresh/", {"refresh": body["refresh"]}, format="json"
    )
    assert refreshed.status_code == 200, refreshed.content
    assert AccessToken(refreshed.json()["access"])["mfa"] is True
    assert RefreshToken(refreshed.json()["refresh"])["mfa"] is True


@pytest.mark.django_db
def test_password_only_tokens_say_no_mfa() -> None:
    get_user_model().objects.create_user("p@x.be", PWD, email_confirmed=True)
    body = (
        APIClient()
        .post(
            "/api/v1/auth/login/", {"email": "p@x.be", "password": PWD}, format="json"
        )
        .json()
    )
    assert AccessToken(body["access"])["mfa"] is False


@pytest.mark.django_db
def test_each_password_step_gets_a_fresh_pending_secret() -> None:
    user = get_user_model().objects.create_superuser("n@x.be", PWD)
    first, _ = mfa.issue_mfa_token(user, remember_me=False)
    _, secret_one = mfa.pending_setup(first)
    second, _ = mfa.issue_mfa_token(user, remember_me=False)
    _, secret_two = mfa.pending_setup(second)
    assert secret_one != secret_two


def test_request_has_mfa_helper() -> None:
    from apps.api_auth.policy import token_has_mfa

    class _Req:
        def __init__(self, auth: Any) -> None:
            self.auth = auth

    assert token_has_mfa(_Req({"mfa": True})) is True
    assert token_has_mfa(_Req({"mfa": False})) is False
    assert token_has_mfa(_Req(None)) is False
