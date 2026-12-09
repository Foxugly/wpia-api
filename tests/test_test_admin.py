"""`manage.py test_admin on|off|status`: the visual-check superadmin account.

The password comes on stdin (never in the process list or shell history)."""

from __future__ import annotations

import io
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from rest_framework.test import APIClient

from apps.accounts.management.commands.test_admin import EMAIL
from tests.factories import client_for

pytestmark = pytest.mark.django_db
SECRET = "a-test-password-long-enough-1"


def _run(*args: str, stdin: str = "") -> str:
    out = io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(stdin)):
        call_command("test_admin", *args, stdout=out)
    return out.getvalue()


def _login(password: str):
    return APIClient().post(
        "/api/v1/auth/login/", {"email": EMAIL, "password": password}, format="json"
    )


def test_on_creates_an_active_superadmin_with_the_stdin_password() -> None:
    _run("on", "--password-stdin", stdin=SECRET + "\n")
    user = get_user_model().objects.get(email=EMAIL)
    assert user.is_active and user.is_superuser and user.email_confirmed
    assert user.check_password(SECRET)
    assert _login(SECRET).status_code == 200


def test_off_blocks_login_and_existing_tokens() -> None:
    _run("on", "--password-stdin", stdin=SECRET)
    user = get_user_model().objects.get(email=EMAIL)
    client = client_for(user)
    _run("off")
    user.refresh_from_db()
    assert not user.is_active and not user.has_usable_password()
    assert _login(SECRET).status_code == 400
    assert client.get("/api/v1/admin/plans/").status_code == 401


def test_on_again_rotates_the_password() -> None:
    _run("on", "--password-stdin", stdin=SECRET)
    _run("off")
    _run("on", "--password-stdin", stdin="another-password-long-enough-2")
    user = get_user_model().objects.get(email=EMAIL)
    assert user.is_active and not user.check_password(SECRET)


def test_short_password_is_refused() -> None:
    with pytest.raises(CommandError):
        _run("on", "--password-stdin", stdin="short")
    assert not get_user_model().objects.filter(email=EMAIL).exists()


def test_status_says_whether_it_is_on() -> None:
    assert "absent" in _run("status")
    _run("on", "--password-stdin", stdin=SECRET)
    assert "on" in _run("status")
    _run("off")
    assert "off" in _run("status")


def test_the_command_never_touches_another_account() -> None:
    other = get_user_model().objects.create_superuser("boss@x.be", SECRET)
    _run("on", "--password-stdin", stdin=SECRET)
    _run("off")
    other.refresh_from_db()
    assert other.is_active and other.check_password(SECRET)
