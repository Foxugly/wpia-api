"""The daily spend alert: one mail a day to the superadmins when today's AI cost
(UTC day, the Costs page's prices) crosses AI_DAILY_ALERT_USD."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from django.core import mail

from apps.ai import alerts
from apps.ai.models import AIUsage, SpendAlert
from tests.factories import make_admin, make_user

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def setup(settings, monkeypatch):
    settings.AI_DAILY_ALERT_USD = Decimal("5")
    settings.AI_PRICES = {"m": (1_000_000, 0, 0, 0)}  # 1 USD per input token
    settings.FRONTEND_URL = "https://wpia.example"
    now = {"at": datetime(2030, 5, 1, 23, 0, tzinfo=UTC)}
    monkeypatch.setattr("django.utils.timezone.now", lambda: now["at"])
    return now


def spend(user, dollars: int) -> AIUsage:
    return AIUsage.objects.create(
        user=user, kind="ask", model="m", input_tokens=dollars, outcome="ok"
    )


def test_below_the_threshold_no_mail() -> None:
    make_admin()
    spend(make_user("a@x.be"), 4)
    assert mail.outbox == []
    assert not SpendAlert.objects.exists()


def test_crossing_it_sends_one_mail_with_the_top_accounts(caplog) -> None:
    make_admin("boss@x.be")
    make_admin("other@x.be")
    a, b, c, d = (make_user(f"{n}@x.be") for n in "abcd")
    spend(a, 1)
    spend(b, 2)
    spend(c, 1)
    with caplog.at_level(logging.WARNING, logger="apps.ai.alerts"):
        spend(d, 3)  # 7 USD: crossed
    assert sorted(m.to[0] for m in mail.outbox) == ["boss@x.be", "other@x.be"]
    body = mail.outbox[0].body
    assert "7.00" in body and "5.00" in body
    assert "d@x.be" in body and "b@x.be" in body
    # Top 3 only.
    assert body.index("d@x.be") < body.index("b@x.be")
    assert "https://wpia.example/admin/costs" in body
    assert any("7.00" in r.getMessage() for r in caplog.records)
    # Still over it: no more mail today.
    spend(a, 3)
    assert len(mail.outbox) == 2
    assert SpendAlert.objects.get().day.isoformat() == "2030-05-01"


def test_the_next_day_it_alerts_again(setup) -> None:
    make_admin()
    spend(None, 6)
    assert len(mail.outbox) == 1
    setup["at"] = datetime(2030, 5, 2, 0, 30, tzinfo=UTC)
    spend(None, 4)  # yesterday's cost does not count
    assert len(mail.outbox) == 1
    spend(None, 2)
    assert len(mail.outbox) == 2


def test_an_alert_never_breaks_the_billing(monkeypatch) -> None:
    make_admin()

    def boom(*_a, **_k):
        raise RuntimeError("mail down")

    monkeypatch.setattr(alerts, "_notify", boom)
    spend(None, 9)
    assert AIUsage.objects.count() == 1


def test_zero_turns_it_off(settings) -> None:
    settings.AI_DAILY_ALERT_USD = Decimal("0")
    make_admin()
    spend(None, 100)
    assert mail.outbox == []


@pytest.mark.parametrize(
    ("lang", "day"),
    [
        ("fr", "1 mai 2030"),
        ("nl", "1 mei 2030"),
        ("en", "May 1, 2030"),
        ("it", "01 Maggio 2030"),
        ("es", "1 de mayo de 2030"),
    ],
)
def test_the_day_is_written_in_the_admins_language(lang, day) -> None:
    admin = make_admin()
    admin.ui_language = lang
    admin.save(update_fields=["ui_language"])
    spend(None, 6)
    body = mail.outbox[0].body
    assert day in body
    assert "2030-05-01" not in body
