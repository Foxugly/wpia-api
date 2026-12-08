"""Turnstile on the mail-sending anonymous endpoints (fleet convention)."""

from __future__ import annotations

from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from rest_framework.test import APIClient

BASE = "/api/v1/auth/"
PWD = "a-long-enough-password"
VERIFY = "apps.accounts.views.verify_turnstile_token"
CALLS = [
    ("password/reset/", {"email": "u@x.be"}),
]


@pytest.fixture
def unconfirmed(db):
    return get_user_model().objects.create_user("u@x.be", PWD)


@pytest.mark.parametrize(("path", "data"), CALLS)
def test_no_secret_no_captcha(unconfirmed, settings, path, data) -> None:
    settings.TURNSTILE_SECRET_KEY = ""
    assert APIClient().post(BASE + path, data, format="json").status_code in (200, 201)
    assert len(mail.outbox) == 1


@pytest.mark.parametrize(("path", "data"), CALLS)
def test_failed_captcha_is_refused_and_sends_nothing(
    unconfirmed, settings, path, data
) -> None:
    settings.TURNSTILE_SECRET_KEY = "secret"
    with mock.patch(VERIFY, return_value=False) as verify:
        resp = APIClient().post(
            BASE + path, {**data, "turnstile_token": "t"}, format="json"
        )
    assert resp.status_code == 400 and resp.json()["code"] == "captcha_failed"
    assert mail.outbox == []
    verify.assert_called_once()


@pytest.mark.parametrize(("path", "data"), CALLS)
def test_valid_captcha_passes(unconfirmed, settings, path, data) -> None:
    settings.TURNSTILE_SECRET_KEY = "secret"
    with mock.patch(VERIFY, return_value=True):
        resp = APIClient().post(
            BASE + path, {**data, "turnstile_token": "t"}, format="json"
        )
    assert resp.status_code in (200, 201)
    assert len(mail.outbox) == 1


def test_verify_is_fail_closed(settings) -> None:
    from apps.accounts.turnstile import verify_turnstile_token

    settings.TURNSTILE_SECRET_KEY = "secret"
    assert verify_turnstile_token("") is False
    with mock.patch("apps.accounts.turnstile.httpx.post", side_effect=OSError("down")):
        assert verify_turnstile_token("t") is False
