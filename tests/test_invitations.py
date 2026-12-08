"""Accounts exist by invitation only; password reset; account deletion."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from rest_framework.test import APIClient

from tests.factories import PWD, client_for, make_admin, make_user

User = get_user_model()
USERS = "/api/v1/admin/users/"
AUTH = "/api/v1/auth/"

pytestmark = pytest.mark.django_db


def _key(kind: str) -> str:
    return mail.outbox[-1].body.split(f"/{kind}/")[1].split()[0]


def _invite(email: str = "new@x.be", **extra):
    admin = User.objects.filter(is_superuser=True).first() or make_admin()
    return client_for(admin).post(USERS, {"email": email, **extra}, format="json")


def _accept(key: str, password: str = PWD):
    return APIClient().post(
        f"{AUTH}invite/accept/", {"key": key, "new_password": password}, format="json"
    )


def _login(email: str, password: str = PWD):
    return APIClient().post(
        f"{AUTH}login/", {"email": email, "password": password}, format="json"
    )


def test_no_public_registration() -> None:
    assert APIClient().post(f"{AUTH}register/", {}).status_code == 404


@pytest.mark.parametrize("mfa", [True, False])
def test_only_the_superadmin_invites(mfa) -> None:
    user = make_user("u@x.be")
    resp = client_for(user, mfa=mfa).post(USERS, {"email": "a@x.be"}, format="json")
    assert resp.status_code == 403 and not mail.outbox


def test_invitation_needs_the_second_factor() -> None:
    resp = client_for(make_admin(), mfa=False).get(USERS)
    assert resp.status_code == 403 and resp.json()["code"] == "mfa_required"


def test_invite_accept_then_sign_in_once() -> None:
    resp = _invite("New@x.be", ui_language="nl")
    assert resp.status_code == 201 and resp.json()["invited"] is True
    assert "/nl/invite/" in mail.outbox[0].body
    assert _login("new@x.be").status_code != 200
    key = _key("invite")
    assert _accept(key).status_code == 200
    login = _login("new@x.be")
    assert login.status_code == 200 and "access" in login.json()
    again = _accept(key, "another-long-password")
    assert again.status_code == 400 and again.json()["code"] == "invalid_key"


def test_weak_password_is_a_coded_error() -> None:
    _invite()
    resp = _accept(_key("invite"), "short-pwd12")
    assert resp.status_code == 400 and resp.json()["code"] == "invalid_password"


def test_existing_account_is_refused_and_pending_one_is_reinvited() -> None:
    make_user("old@x.be")
    resp = _invite("OLD@x.be")
    assert resp.status_code == 400 and resp.json()["code"] == "account_exists"
    _invite("p@x.be")
    _invite("p@x.be")
    assert User.objects.filter(email="p@x.be").count() == 1
    assert len(mail.outbox) == 2


def test_invite_and_reset_keys_are_not_interchangeable() -> None:
    _invite()
    key = _key("invite")
    reset = APIClient().post(
        f"{AUTH}password/reset/confirm/",
        {"key": key, "new_password": PWD},
        format="json",
    )
    assert reset.status_code == 400
    make_user("r@x.be")
    APIClient().post(f"{AUTH}password/reset/", {"email": "r@x.be"}, format="json")
    assert _accept(_key("reset")).status_code == 400


def test_deactivated_invitation_cannot_be_accepted() -> None:
    pk = _invite().json()["id"]
    admin = client_for(User.objects.get(is_superuser=True))
    off = admin.patch(f"{USERS}{pk}/", {"is_active": False}, format="json")
    assert off.status_code == 200
    assert _accept(_key("invite")).status_code == 400


def test_reset_is_silent_about_unknown_accounts() -> None:
    make_user("r@x.be", ui_language="en")
    c = APIClient()
    known = c.post(f"{AUTH}password/reset/", {"email": "r@x.be"}, format="json")
    ghost = c.post(f"{AUTH}password/reset/", {"email": "no@x.be"}, format="json")
    assert (known.status_code, known.json()) == (ghost.status_code, ghost.json())
    assert len(mail.outbox) == 1
    new = "another-long-password"
    ok = c.post(
        f"{AUTH}password/reset/confirm/",
        {"key": _key("reset"), "new_password": new},
        format="json",
    )
    assert ok.status_code == 200 and _login("r@x.be", new).status_code == 200


def test_every_mail_exists_in_every_ui_language() -> None:
    from apps.accounts import emails
    from apps.accounts.models import UI_LANGUAGES

    for lang, _ in UI_LANGUAGES:
        user = make_user(f"{lang}@x.be", ui_language=lang)
        emails.send_invitation(user)
        emails.send_password_reset(user)
    assert len(mail.outbox) == 2 * len(UI_LANGUAGES)
    assert all(m.subject.startswith("WPIA") for m in mail.outbox)


def test_delete_own_account_needs_the_password() -> None:
    user = make_user("bye@x.be")
    c = client_for(user)
    bad = c.post(f"{AUTH}me/delete/", {"current_password": "nope"}, format="json")
    assert bad.status_code == 400 and bad.json()["code"] == "invalid_password"
    ok = c.post(f"{AUTH}me/delete/", {"current_password": PWD}, format="json")
    assert ok.status_code == 204 and not User.objects.filter(email="bye@x.be").exists()


def test_superadmin_account_cannot_be_deleted_or_deactivated() -> None:
    admin = make_admin()
    c = client_for(admin)
    gone = c.post(f"{AUTH}me/delete/", {"current_password": PWD}, format="json")
    off = c.patch(f"{USERS}{admin.pk}/", {"is_active": False}, format="json")
    assert {gone.json()["code"], off.json()["code"]} == {"superadmin_protected"}
    admin.refresh_from_db()
    assert admin.is_active
