# ruff: noqa: F401, F811 (imported fixtures)
"""« Rejouer les questions signalées liées »: the flagged, still open answers an
interpretation answers, listed with what replaying them should cost (invented
texts, fake Claude never called)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from apps.ai.models import AIUsage
from apps.chat.models import Conversation, Feedback, Message, MessageCitation
from apps.rules.models import Interpretation, RuleSource
from apps.rules.services import activate, import_rules, save_interpretation
from tests.factories import client_for, make_admin, make_user
from tests.test_answer import RULES, claude, version

pytestmark = pytest.mark.django_db


def url(note: Interpretation) -> str:
    return f"/api/v1/admin/interpretations/{note.pk}/replays/"


@pytest.fixture
def admin():
    return client_for(make_admin())


def gap(
    *articles, covered=True, report=True, handled=False, notes=(), text="q"
) -> Message:
    """An answer to `text` citing these articles (and interpretations)."""
    conversation = Conversation.objects.create(user=make_user(f"{text}@x.be"))
    Message.objects.create(conversation=conversation, role="user", text=text)
    out = Message.objects.create(
        conversation=conversation,
        role="assistant",
        text="answer",
        covered=covered,
        handled=handled,
    )
    for position, article in enumerate(articles, 1):
        MessageCitation.objects.create(
            message=out, article=article, position=position, label=article.number
        )
    for position, note in enumerate(notes, len(articles) + 1):
        MessageCitation.objects.create(
            message=out, interpretation=note, position=position, label=note.title
        )
    if report:
        Feedback.objects.create(message=out, comment="wrong")
    return out


def ids(response) -> list[int]:
    return sorted(q["id"] for q in response.json()["questions"])


def test_open_flagged_answers_citing_its_articles_are_listed(admin, version) -> None:
    a21 = version.articles.get(number="2.1")
    a22 = version.articles.get(number="2.2")
    a11 = version.articles.get(number="1.1")
    note = save_interpretation(Interpretation(title="t", text="x"), [a21])
    reported = gap(a21, text="a")
    not_covered = gap(a21, a11, covered=False, report=False, text="b")
    gap(a22, text="other-article")
    gap(a21, handled=True, text="handled")
    gap(a21, report=False, text="not-flagged")
    response = admin.get(url(note))
    assert response.status_code == 200, response.content
    assert ids(response) == sorted([reported.pk, not_covered.pk])
    assert response.json()["count"] == 2
    row = response.json()["questions"][0]
    assert row["question"] and row["drafted_from"] is False


def test_a_report_handled_elsewhere_is_not_open(admin, version) -> None:
    a21 = version.articles.get(number="2.1")
    note = save_interpretation(Interpretation(title="t", text="x"), [a21])
    reply = gap(a21)
    Feedback.objects.filter(message=reply).update(handled=True)
    assert ids(admin.get(url(note))) == []


def test_an_included_point_counts_as_its_rule(admin, version) -> None:
    rule = version.articles.get(number="1.1")
    point = version.articles.get(number="1.1.1")
    note = save_interpretation(Interpretation(title="t", text="x"), [rule])
    reply = gap(point)
    assert ids(admin.get(url(note))) == [reply.pk]


def test_the_same_rule_in_another_edition_or_language_counts(admin, version) -> None:
    other = import_rules(
        version.source, edition="2030", language="fr", data=RULES.encode(), name="f.md"
    ).version
    elsewhere = RuleSource.objects.create(slug="other", name="Other")
    foreign = import_rules(
        elsewhere, edition="1", language="en", data=RULES.encode(), name="o.md"
    ).version
    note = save_interpretation(
        Interpretation(title="t", text="x"), [version.articles.get(number="2.1")]
    )
    same_rule = gap(other.articles.get(number="2.1"), text="fr")
    gap(foreign.articles.get(number="2.1"), text="other-source")
    assert ids(admin.get(url(note))) == [same_rule.pk]


def test_answers_citing_it_or_its_translations_count(admin, version) -> None:
    a21 = version.articles.get(number="2.1")
    a22 = version.articles.get(number="2.2")
    note = save_interpretation(Interpretation(title="t", text="x"), [a21])
    note.group = "00000000-0000-0000-0000-000000000001"
    note.save(update_fields=["group"])
    sibling = save_interpretation(
        Interpretation(title="s", text="y", group=note.group), [a22]
    )
    reply = gap(notes=[sibling])
    assert ids(admin.get(url(note))) == [reply.pk]


def test_the_answer_it_was_drafted_from_is_listed_even_handled(admin, version) -> None:
    a21 = version.articles.get(number="2.1")
    # Not covered, nothing cited: only the link tells it.
    source = gap(covered=False, report=False, handled=True)
    note = save_interpretation(
        Interpretation(title="t", text="x", source_message=source), [a21]
    )
    rows = admin.get(url(note)).json()["questions"]
    assert [(r["id"], r["drafted_from"]) for r in rows] == [(source.pk, True)]


def test_newest_first_and_each_answer_once(admin, version) -> None:
    a11 = version.articles.get(number="1.1")
    a21 = version.articles.get(number="2.1")
    a22 = version.articles.get(number="2.2")
    note = save_interpretation(Interpretation(title="t", text="x"), [a21, a22])
    old = gap(a21, a22, text="old")
    new = gap(a22, a11, text="new")
    rows = admin.get(url(note)).json()["questions"]
    assert [r["id"] for r in rows] == [new.pk, old.pk]


def test_the_cost_is_estimated_from_the_last_replays(admin, version) -> None:
    a21 = version.articles.get(number="2.1")
    note = save_interpretation(Interpretation(title="t", text="x"), [a21])
    gap(a21, text="a")
    gap(a21, text="b")
    for cost in ("0.10", "0.30"):
        AIUsage.objects.create(kind="replay", outcome="ok", cost=Decimal(cost))
    AIUsage.objects.create(kind="ask", outcome="ok", cost=Decimal("5"))
    out = admin.get(url(note)).json()
    assert Decimal(out["unit_cost"]) == Decimal("0.2")
    assert Decimal(out["estimated_cost"]) == Decimal("0.4")


def test_without_any_replay_the_answers_cost_is_used(admin, version) -> None:
    note = save_interpretation(
        Interpretation(title="t", text="x"), [version.articles.get(number="2.1")]
    )
    gap(version.articles.get(number="2.1"))
    AIUsage.objects.create(kind="ask", outcome="ok", cost=Decimal("0.05"))
    AIUsage.objects.create(kind="ask", outcome="ok", cost=None)
    out = admin.get(url(note)).json()
    assert Decimal(out["unit_cost"]) == Decimal("0.05")
    assert Decimal(out["estimated_cost"]) == Decimal("0.05")


def test_no_known_cost(admin, version) -> None:
    note = save_interpretation(
        Interpretation(title="t", text="x"), [version.articles.get(number="2.1")]
    )
    out = admin.get(url(note)).json()
    assert out == {
        "count": 0,
        "unit_cost": None,
        "estimated_cost": None,
        "questions": [],
    }


def test_a_draft_has_nothing_to_replay(admin, version) -> None:
    note = save_interpretation(
        Interpretation(title="t", text="x", status=Interpretation.DRAFT),
        [version.articles.get(number="2.1")],
    )
    response = admin.get(url(note))
    assert response.status_code == 409
    assert response.json()["code"] == "interpretation_not_validated"


def test_for_the_superadmin_only(version) -> None:
    note = save_interpretation(
        Interpretation(title="t", text="x"), [version.articles.get(number="2.1")]
    )
    user = client_for(make_user("p@x.be"))
    assert user.get(url(note)).status_code == 403
    assert client_for(make_user("anon@x.be"), mfa=False).get(url(note)).status_code in (
        401,
        403,
    )


def test_unknown_interpretation(admin, version) -> None:
    assert admin.get("/api/v1/admin/interpretations/999999/replays/").status_code == 404
