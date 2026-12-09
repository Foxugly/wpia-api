"""What each question cost, in tokens and in dollars, for the superadmin only."""

from __future__ import annotations

from decimal import Decimal

import pytest

from apps.ai.models import AIUsage
from apps.ai.pricing import cost
from apps.chat.models import Message
from tests.factories import client_for, make_admin, make_user
from tests.test_answer import claude, version  # noqa: F401
from tests.test_api import API, ask

pytestmark = pytest.mark.django_db

#: The fake Claude answers as model « m »: 100 tokens in, 20 out.
PRICES = {"m": (4, 20, Decimal("0.2"), 5)}


@pytest.fixture(autouse=True)
def prices(settings):
    settings.AI_PRICES = {**settings.AI_PRICES, **PRICES}


def test_price_of_a_call_per_million_tokens() -> None:
    assert cost("claude-opus-5-5", 1_000_000, 100_000, 0, 0) == Decimal("6")
    assert cost("claude-opus-5-5", 0, 0, 1_000_000, 1_000_000) == Decimal("5.2")
    assert cost("voyage-4-large", 1_000_000, 0, 0, 0) == Decimal("0.12")


def test_a_dated_model_has_the_price_of_its_name() -> None:
    assert cost("claude-opus-5-5-20261201", 1_000_000, 0, 0, 0) == Decimal("4")


def test_an_unknown_model_has_no_price() -> None:
    assert cost("other", 1, 1, 0, 0) is None


@pytest.mark.usefixtures("version")
def test_each_call_is_tied_to_its_question_with_its_cost() -> None:
    user = make_user("u@x.be")
    ask(client_for(user))
    question = Message.objects.get(role=Message.USER)
    call = AIUsage.objects.get(kind="ask")
    assert call.question == question
    # 100 × 4 + 20 × 20 per million.
    assert call.cost == Decimal("0.0008")


def test_only_the_superadmin_sees_the_costs() -> None:
    user = make_user("u@x.be")
    for path in ("admin/usage/", "admin/usage/questions/"):
        assert client_for(user).get(f"{API}{path}").status_code == 403
        admin = make_admin(f"a-{len(path)}@x.be")
        assert client_for(admin, mfa=False).get(f"{API}{path}").status_code == 403


@pytest.mark.usefixtures("version")
def test_totals_per_day_per_account_and_per_model() -> None:
    alice, bob = make_user("alice@x.be"), make_user("bob@x.be")
    ask(client_for(alice))
    ask(client_for(alice), "splashes again")
    # Not the same first question: it would be answered without Claude.
    ask(client_for(bob), "bob splashes")
    body = client_for(make_admin()).get(f"{API}admin/usage/?days=7").json()
    assert body["totals"]["questions"] == 3
    assert body["totals"]["input_tokens"] == 300
    assert Decimal(body["totals"]["cost"]) == Decimal("0.0024")
    assert [d["questions"] for d in body["by_day"]] == [3]
    by_user = {u["email"]: u for u in body["by_user"]}
    assert by_user["alice@x.be"]["questions"] == 2
    assert Decimal(by_user["bob@x.be"]["cost"]) == Decimal("0.0008")
    assert [(m["kind"], m["model"], m["calls"]) for m in body["by_model"]] == [
        ("ask", "m", 3)
    ]


@pytest.mark.usefixtures("version")
def test_the_questions_with_their_cost_newest_first() -> None:
    ask(client_for(make_user("u@x.be")), "who splashes")
    body = client_for(make_admin()).get(f"{API}admin/usage/questions/").json()
    [row] = body["results"]
    assert (row["email"], row["text"]) == ("u@x.be", "who splashes")
    assert (row["input_tokens"], row["output_tokens"], row["calls"]) == (100, 20, 1)
    assert Decimal(row["cost"]) == Decimal("0.0008")


@pytest.mark.usefixtures("version")
def test_from_an_account_to_its_questions_and_back() -> None:
    alice, bob = make_user("alice@x.be"), make_user("bob@x.be")
    ask(client_for(alice), "alice splashes")
    ask(client_for(bob), "bob splashes")
    admin = client_for(make_admin())
    stats = admin.get(f"{API}admin/usage/").json()
    ids = {u["email"]: u["user"] for u in stats["by_user"]}
    body = admin.get(f"{API}admin/usage/questions/?user={ids['alice@x.be']}").json()
    [row] = body["results"]
    assert (row["text"], row["user"]) == ("alice splashes", ids["alice@x.be"])


@pytest.mark.usefixtures("version")
def test_the_questions_of_the_period_only() -> None:
    from datetime import timedelta

    from django.utils import timezone

    ask(client_for(make_user("u@x.be")), "old splashes")
    Message.objects.filter(text="old splashes").update(
        created_at=timezone.now() - timedelta(days=40)
    )
    ask(client_for(make_user("v@x.be")), "new splashes")
    admin = client_for(make_admin())
    body = admin.get(f"{API}admin/usage/questions/?days=30").json()
    assert [r["text"] for r in body["results"]] == ["new splashes"]
    assert admin.get(f"{API}admin/usage/questions/?user=x").status_code == 400
