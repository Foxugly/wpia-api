"""Registration with a mailed confirmation; plans and their daily questions."""

from __future__ import annotations

import io
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Plan
from apps.chat import answer, quota
from apps.chat.models import Conversation, DailyUsage
from tests.factories import PWD, client_for, make_admin, make_user
from tests.test_answer import claude, version  # noqa: F401
from tests.test_api import ask, events

pytestmark = pytest.mark.django_db
User = get_user_model()
AUTH = "/api/v1/auth/"
API = "/api/v1/"


def _register(email: str = "new@x.be", **extra):
    return APIClient().post(
        f"{AUTH}register/", {"email": email, **extra}, format="json"
    )


def _key() -> str:
    return mail.outbox[-1].body.split("/signup/")[1].split()[0]


def _login(email: str, password: str = PWD):
    return APIClient().post(
        f"{AUTH}login/", {"email": email, "password": password}, format="json"
    )


def _plan(name: str) -> Plan:
    return Plan.objects.get(name=name)


# --- Registration ---------------------------------------------------------


def test_registration_mails_a_link_that_sets_the_password() -> None:
    response = _register("New@X.be ", ui_language="nl")
    assert response.status_code == 200
    user = User.objects.get(email="new@x.be")
    assert not user.email_confirmed and not user.has_usable_password()
    assert user.ui_language == "nl"
    assert mail.outbox[-1].to == ["new@x.be"]
    assert "/nl/signup/" in mail.outbox[-1].body
    assert _login("new@x.be").status_code == 400
    accepted = APIClient().post(
        f"{AUTH}invite/accept/", {"key": _key(), "new_password": PWD}, format="json"
    )
    assert accepted.status_code == 200
    assert _login("new@x.be").status_code == 200


def test_the_link_works_once() -> None:
    _register()
    key = _key()
    body = {"key": key, "new_password": PWD}
    assert APIClient().post(f"{AUTH}invite/accept/", body).status_code == 200
    again = APIClient().post(f"{AUTH}invite/accept/", body)
    assert again.json()["code"] == "invalid_key"


def test_registration_never_tells_whether_an_account_exists() -> None:
    make_user("old@x.be")
    first, known = _register("new@x.be"), _register("old@x.be")
    assert (first.status_code, first.json()) == (known.status_code, known.json())
    assert User.objects.filter(email="old@x.be").get().has_usable_password()
    # The owner of the existing account is told, and gets no new key.
    assert mail.outbox[-1].to == ["old@x.be"]
    assert "/forgot-password" in mail.outbox[-1].body
    assert "/signup/" not in mail.outbox[-1].body


def test_registering_again_sends_a_new_link() -> None:
    _register()
    _register()
    assert len(mail.outbox) == 2 and User.objects.count() == 1


def test_a_deactivated_account_gets_nothing() -> None:
    make_user("off@x.be", is_active=False)
    assert _register("off@x.be").status_code == 200
    assert not mail.outbox


def test_registration_needs_the_captcha(settings, monkeypatch) -> None:
    settings.TURNSTILE_SECRET_KEY = "secret"
    monkeypatch.setattr(
        "apps.accounts.views.verify_turnstile_token", lambda token, ip: token == "ok"
    )
    assert _register().json()["code"] == "captcha_failed"
    assert not User.objects.exists() and not mail.outbox
    assert _register(turnstile_token="ok").status_code == 200


def test_registration_shares_the_mail_throttle() -> None:
    from apps.accounts.throttles import EmailRateThrottle
    from apps.accounts.views import PasswordResetView, RegisterView

    assert RegisterView.throttle_classes == PasswordResetView.throttle_classes
    assert RegisterView.throttle_classes == [EmailRateThrottle]


def test_unconfirmed_accounts_are_purged(settings) -> None:
    settings.UNCONFIRMED_DAYS = 7
    _register("old@x.be")
    _register("new@x.be")
    User.objects.filter(email="old@x.be").update(
        date_joined=timezone.now() - timedelta(days=8)
    )
    confirmed = make_user("kept@x.be")
    User.objects.filter(pk=confirmed.pk).update(
        date_joined=timezone.now() - timedelta(days=30)
    )
    make_admin()
    out = io.StringIO()
    call_command("purge_accounts", stdout=out)
    assert "1 unconfirmed" in out.getvalue()
    assert sorted(User.objects.values_list("email", flat=True)) == [
        "admin@x.be", "kept@x.be", "new@x.be",
    ]  # fmt: skip


# --- Plans and the daily quota ---------------------------------------------


def test_the_launch_plans_exist() -> None:
    plans = [(p.name, p.daily_questions, p.is_default) for p in Plan.objects.all()]
    assert plans == [
        ("Gratuit", 5, True),
        ("Starter", 10, False),
        ("Pro", 50, False),
        ("Ultimate", None, False),
    ]


def test_a_new_account_has_the_default_plan() -> None:
    user = make_user("u@x.be")
    assert quota.plan_of(user).name == "Gratuit" and quota.limit_of(user) == 5


def test_a_plan_ends_on_its_last_day() -> None:
    user = make_user("u@x.be", plan=_plan("Pro"), plan_until=quota.today())
    assert quota.limit_of(user) == 50
    user.plan_until = quota.today() - timedelta(days=1)
    assert quota.limit_of(user) == 5


def test_unlimited_plans_and_the_superadmin_have_no_limit() -> None:
    assert quota.limit_of(make_user("u@x.be", plan=_plan("Ultimate"))) is None
    assert quota.limit_of(make_admin()) is None


def test_questions_stop_at_the_plan_limit(version) -> None:  # noqa: F811
    Plan.objects.filter(name="Gratuit").update(daily_questions=2)
    user = make_user("u@x.be")
    api = client_for(user)
    ask(api)
    ask(api)
    response = api.post(f"{API}ask/", {"question": "x"}, format="json")
    assert (response.status_code, response.json()["code"]) == (429, "quota_exceeded")
    usage = api.get(f"{API}usage/").json()
    assert (usage["plan"], usage["limit"], usage["used"], usage["remaining"]) == (
        "Gratuit", 2, 2, 0,
    )  # fmt: skip
    # Another day, a fresh count.
    DailyUsage.objects.update(day=quota.today() - timedelta(days=1))
    ask(api)


def test_deleting_conversations_does_not_give_questions_back(version) -> None:  # noqa: F811
    Plan.objects.filter(name="Gratuit").update(daily_questions=1)
    api = client_for(make_user("u@x.be"))
    ask(api)
    Conversation.objects.all().delete()
    response = api.post(f"{API}ask/", {"question": "x"}, format="json")
    assert response.json()["code"] == "quota_exceeded"


def test_a_failed_answer_does_not_count(version, claude) -> None:  # noqa: F811
    api = client_for(make_user("u@x.be"))
    claude.error = RuntimeError("boom")
    response = api.post(f"{API}ask/", {"question": "splashes"}, format="json")
    assert events(response)[-1] == ("error", {"code": "server_error"})
    assert api.get(f"{API}usage/").json()["used"] == 0


def test_the_global_cap_stops_only_the_free_accounts(
    version,  # noqa: F811
    settings,
) -> None:
    settings.ASK_DAILY_GLOBAL = 1
    ask(client_for(make_user("a@x.be")))
    response = client_for(make_user("b@x.be")).post(
        f"{API}ask/", {"question": "x"}, format="json"
    )
    assert (response.status_code, response.json()["code"]) == (429, "service_busy")
    # Paying accounts and the superadmin neither count nor wait.
    pro = client_for(make_user("p@x.be", plan=_plan("Pro")))
    ask(pro)
    ask(pro)
    ask(client_for(make_admin()))


def test_a_reader_who_leaves_still_uses_the_question(version) -> None:  # noqa: F811
    user = make_user("u@x.be")
    conversation = Conversation.objects.create(user=user)
    day = quota.take(user)
    events = answer.ask(conversation, "splashes", day)
    next(events)
    events.close()  # the reader left: the answer was (being) written
    assert quota.used(user) == 1


def test_a_server_failure_gives_the_question_back(version, claude) -> None:  # noqa: F811
    user = make_user("u@x.be")
    claude.error = RuntimeError("boom")
    day = quota.take(user)
    list(answer.ask(Conversation.objects.create(user=user), "splashes", day))
    assert quota.used(user) == 0


def test_a_failure_after_the_text_was_shown_keeps_the_question(
    version,  # noqa: F811
    monkeypatch,
) -> None:
    user = make_user("u@x.be")

    def broken(*args, **kwargs):
        raise RuntimeError("the conversation was deleted meanwhile")

    monkeypatch.setattr(answer, "_save", broken)
    day = quota.take(user)
    got = list(answer.ask(Conversation.objects.create(user=user), "splashes", day))
    assert got[-1] == ("error", {"code": "server_error"})
    assert quota.used(user) == 1


def test_only_free_accounts_count_toward_the_cap() -> None:
    from apps.chat.models import DailyUsage

    quota.take(make_user("free@x.be"))
    quota.take(make_user("pro@x.be", plan=_plan("Pro")))
    flags = dict(DailyUsage.objects.values_list("user__email", "free"))
    assert flags == {"free@x.be": True, "pro@x.be": False}


def test_a_refused_question_gives_the_slot_back(version) -> None:  # noqa: F811
    Plan.objects.filter(name="Gratuit").update(daily_questions=0)
    api = client_for(make_user("u@x.be"))
    for _ in range(3):
        response = api.post(f"{API}ask/", {"question": "x"}, format="json")
        assert response.json()["code"] == "quota_exceeded"
    assert not Conversation.objects.exists()


def test_usage_says_when_the_count_resets(settings) -> None:
    settings.QUOTA_TIME_ZONE = "Europe/Brussels"
    usage = client_for(make_user("u@x.be")).get(f"{API}usage/").json()
    assert (usage["used"], usage["remaining"]) == (0, 5)
    reset = datetime.fromisoformat(usage["resets_at"]).astimezone(
        ZoneInfo("Europe/Brussels")
    )
    assert (reset.date(), reset.time()) == (quota.today() + timedelta(days=1), time())


def test_the_superadmin_usage_has_no_plan() -> None:
    usage = client_for(make_admin()).get(f"{API}usage/").json()
    assert (usage["plan"], usage["limit"], usage["remaining"]) == (None, None, None)


# --- Administration of plans -------------------------------------------------


@pytest.fixture
def admin():
    return client_for(make_admin())


def test_the_superadmin_sets_an_accounts_plan(admin) -> None:
    user = make_user("u@x.be")
    pro = _plan("Pro")
    until = (quota.today() + timedelta(days=30)).isoformat()
    response = admin.patch(
        f"{API}admin/users/{user.pk}/",
        {"plan": pro.pk, "plan_until": until},
        format="json",
    )
    body = response.json()
    assert (body["plan"], body["plan_until"], body["plan_in_force"]) == (
        pro.pk, until, "Pro",
    )  # fmt: skip
    assert body["questions_today"] == 0 and body["is_active"] is True
    back = admin.patch(f"{API}admin/users/{user.pk}/", {"plan": None}, format="json")
    assert back.json()["plan_in_force"] == "Gratuit"


def test_deactivating_still_works_alone(admin) -> None:
    user = make_user("u@x.be", plan=_plan("Pro"))
    body = admin.patch(
        f"{API}admin/users/{user.pk}/", {"is_active": False}, format="json"
    ).json()
    assert body["is_active"] is False and body["plan_in_force"] == "Pro"


def test_the_superadmin_edits_the_plans(admin) -> None:
    created = admin.post(
        f"{API}admin/plans/", {"name": "Club", "daily_questions": 20}, format="json"
    )
    assert created.status_code == 201 and created.json()["users"] == 0
    pk = created.json()["id"]
    admin.patch(f"{API}admin/plans/{pk}/", {"daily_questions": 25}, format="json")
    assert Plan.objects.get(pk=pk).daily_questions == 25
    listed = admin.get(f"{API}admin/plans/").json()
    assert [p["name"] for p in listed][-1] == "Club"
    assert admin.delete(f"{API}admin/plans/{pk}/").status_code == 204


def test_one_default_plan_always(admin) -> None:
    gratuit, starter = _plan("Gratuit"), _plan("Starter")
    refused = admin.patch(
        f"{API}admin/plans/{gratuit.pk}/", {"is_default": False}, format="json"
    )
    assert refused.json()["code"] == "default_plan_required"
    assert admin.delete(f"{API}admin/plans/{gratuit.pk}/").json()["code"] == (
        "default_plan_required"
    )
    admin.patch(f"{API}admin/plans/{starter.pk}/", {"is_default": True}, format="json")
    assert list(Plan.objects.filter(is_default=True)) == [starter]
    assert quota.limit_of(make_user("u@x.be")) == 10


def test_a_plan_in_use_is_not_deleted(admin) -> None:
    pro = _plan("Pro")
    make_user("u@x.be", plan=pro)
    assert admin.delete(f"{API}admin/plans/{pro.pk}/").json()["code"] == "plan_in_use"
    assert admin.get(f"{API}admin/plans/").json()[2]["users"] == 1


def test_plans_are_for_the_superadmin_with_the_second_factor() -> None:
    user = client_for(make_user("u@x.be"))
    assert user.get(f"{API}admin/plans/").status_code == 403
    no_mfa = client_for(make_admin(), mfa=False)
    assert no_mfa.get(f"{API}admin/plans/").json()["code"] == "mfa_required"
