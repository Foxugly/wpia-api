"""The superadmin lists: filtering accounts, editing and deleting them and versions."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model

from apps.accounts.models import Plan
from apps.ai.models import AIUsage
from apps.chat.models import Conversation, Message
from apps.rules.models import RuleVersion
from tests.factories import client_for, make_admin, make_user
from tests.test_answer import claude, version  # noqa: F401

pytestmark = pytest.mark.django_db
User = get_user_model()
API = "/api/v1/"
USERS = f"{API}admin/users/"


@pytest.fixture
def boss():
    return make_admin()


@pytest.fixture
def admin(boss):
    return client_for(boss)


def _emails(admin, **params) -> list[str]:
    response = admin.get(USERS, params)
    assert response.status_code == 200, response.content
    return [u["email"] for u in response.json()["results"]]


# --- Filtering the accounts ----------------------------------------------------


def test_the_text_filter_looks_at_the_email_and_the_names(admin) -> None:
    make_user("anna@x.be", first_name="Anna")
    make_user("b@x.be", last_name="Vandersmissen")
    make_user("c@x.be")
    assert _emails(admin, q="ANNA") == ["anna@x.be"]
    assert _emails(admin, q="smiss") == ["b@x.be"]
    assert _emails(admin, q="c@") == ["c@x.be"]


def test_the_status_filter(admin) -> None:
    make_user("on@x.be")
    make_user("off@x.be", is_active=False)
    make_user("new@x.be", email_confirmed=False)
    assert _emails(admin, status="active") == ["admin@x.be", "on@x.be"]
    assert _emails(admin, status="blocked") == ["off@x.be"]
    assert _emails(admin, status="invited") == ["new@x.be"]
    assert admin.get(USERS, {"status": "x"}).json()["code"] == "invalid_filter"


def test_the_plan_filter(admin) -> None:
    pro = Plan.objects.get(name="Pro")
    make_user("pro@x.be", plan=pro)
    make_user("free@x.be")
    assert _emails(admin, plan=pro.pk) == ["pro@x.be"]
    assert _emails(admin, plan="none") == ["admin@x.be", "free@x.be"]
    assert _emails(admin, plan="none", q="free") == ["free@x.be"]
    assert admin.get(USERS, {"plan": "pro"}).json()["code"] == "invalid_filter"


# --- Editing and deleting an account -------------------------------------------


def test_the_superadmin_edits_the_names(admin) -> None:
    user = make_user("u@x.be", first_name="Old")
    body = admin.patch(
        f"{USERS}{user.pk}/", {"first_name": " Ann ", "last_name": "Lee"}, format="json"
    ).json()
    assert (body["first_name"], body["last_name"]) == ("Ann", "Lee")
    user.refresh_from_db()
    assert (user.first_name, user.last_name) == ("Ann", "Lee")


def test_deleting_an_account_keeps_its_costs_anonymous(admin) -> None:
    user = make_user("u@x.be")
    conversation = Conversation.objects.create(user=user)
    question = Message.objects.create(
        conversation=conversation, role=Message.USER, text="q"
    )
    usage = AIUsage.objects.create(
        user=user, question=question, kind="ask", outcome="ok"
    )
    assert admin.delete(f"{USERS}{user.pk}/").status_code == 204
    assert not User.objects.filter(pk=user.pk).exists()
    assert not Conversation.objects.exists()
    usage.refresh_from_db()
    assert (usage.user, usage.question) == (None, None)


def test_the_superadmin_cannot_delete_itself_nor_another_superadmin(
    admin, boss
) -> None:
    assert admin.delete(f"{USERS}{boss.pk}/").json()["code"] == "cannot_delete_self"
    other = make_admin("other@x.be")
    assert admin.delete(f"{USERS}{other.pk}/").json()["code"] == (
        "superadmin_protected"
    )
    assert User.objects.filter(is_superuser=True).count() == 2
    assert admin.delete(f"{USERS}999999/").status_code == 404


def test_only_the_superadmin_deletes_accounts() -> None:
    user = make_user("u@x.be")
    other = make_user("v@x.be")
    assert client_for(user).delete(f"{USERS}{other.pk}/").status_code == 403
    no_mfa = client_for(make_admin(), mfa=False)
    assert no_mfa.delete(f"{USERS}{other.pk}/").json()["code"] == "mfa_required"
    assert User.objects.filter(pk=other.pk).exists()


# --- Editing a version -----------------------------------------------------------


def test_the_superadmin_edits_a_versions_metadata(admin, version) -> None:  # noqa: F811
    url = f"{API}admin/versions/{version.pk}/"
    body = {"edition": " 2030b ", "valid_from": "2030-01-01", "valid_to": "2031-12-31"}
    got = admin.patch(url, body, format="json").json()
    assert (got["edition"], got["valid_from"], got["valid_to"]) == (
        "2030b", "2030-01-01", "2031-12-31",
    )  # fmt: skip
    assert got["active"] is True  # untouched
    cleared = admin.patch(url, {"valid_to": None}, format="json").json()
    assert cleared["valid_to"] is None and cleared["valid_from"] == "2030-01-01"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"edition": "  "}, None),  # the serializer refuses it
        ({"valid_from": "2031-02-01", "valid_to": "2031-01-01"}, "invalid_dates"),
        ({"edition": "2031"}, "version_exists"),
    ],
)
def test_a_bad_version_edit_is_refused(admin, version, body, code) -> None:  # noqa: F811
    RuleVersion.objects.create(
        source=version.source, edition="2031", language="en", state="ready"
    )
    response = admin.patch(f"{API}admin/versions/{version.pk}/", body, format="json")
    assert response.status_code == 400
    if code:
        assert response.json()["code"] == code
    version.refresh_from_db()
    assert (version.edition, version.valid_from) == ("2030", None)


def test_a_refused_activation_undoes_the_edit(admin, version) -> None:  # noqa: F811
    other = RuleVersion.objects.create(
        source=version.source, edition="2031", language="en", state="ready"
    )
    url = f"{API}admin/versions/{other.pk}/"
    body = {"edition": "2032", "active": True}
    assert admin.patch(url, body, format="json").json()["code"] == "version_not_ready"
    other.refresh_from_db()
    assert other.edition == "2031"
