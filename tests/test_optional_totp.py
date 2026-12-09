"""`SUPERADMIN_TOTP = False`: the superadmin signs in with the password alone.

The owner's choice until the paid launch (2026-12-09); `True` (the default)
asks for the second factor again, without a deploy."""

from __future__ import annotations

import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from tests.factories import PWD, client_for, make_admin

pytestmark = pytest.mark.django_db
ADMIN = "/api/v1/admin/plans/"


def _login(email: str):
    return APIClient().post(
        "/api/v1/auth/login/", {"email": email, "password": PWD}, format="json"
    )


@override_settings(SUPERADMIN_TOTP=False)
def test_without_totp_the_superadmin_gets_tokens_from_the_password() -> None:
    make_admin("boss@x.be")
    body = _login("boss@x.be").json()
    assert "access" in body and "mfa_token" not in body


@override_settings(SUPERADMIN_TOTP=False)
def test_without_totp_the_administration_opens_without_the_claim() -> None:
    admin = make_admin()
    assert client_for(admin, mfa=False).get(ADMIN).status_code == 200


@override_settings(SUPERADMIN_TOTP=True)
def test_with_totp_the_claim_is_required_again() -> None:
    admin = make_admin()
    assert client_for(admin, mfa=False).get(ADMIN).status_code == 403
    assert "mfa_token" in _login("admin@x.be").json()
