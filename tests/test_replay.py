# ruff: noqa: F401, F811 (imported fixtures)
"""« Rejouer la question »: the same pipeline as an answer, for the superadmin,
without reuse nor quota; « Ajouter au jeu de test »: eval cases in the database,
read by `run_eval --from-db` (fake Claude, invented texts)."""

from __future__ import annotations

import io

import pytest
from django.core.management import call_command

from apps.ai.models import AIUsage
from apps.chat import answer
from apps.chat.models import (
    Conversation,
    DailyUsage,
    Feedback,
    Message,
    MessageCitation,
)
from apps.rules.models import Interpretation
from apps.rules.services import save_interpretation
from apps.search.models import EvalCase
from tests.factories import client_for, make_admin, make_user
from tests.test_answer import cite, claude, version

pytestmark = pytest.mark.django_db
REPLAY = "/api/v1/admin/replay/"
CASES = "/api/v1/admin/eval-cases/"


@pytest.fixture
def admin_user():
    return make_admin()


@pytest.fixture
def admin(admin_user):
    return client_for(admin_user)


@pytest.fixture
def reply(version):
    """A reported answer to « splashes », citing 2.1, and reusable."""
    user = make_user("player@x.be")
    conversation = Conversation.objects.create(user=user)
    Message.objects.create(conversation=conversation, role="user", text="splashes")
    out = Message.objects.create(
        conversation=conversation,
        role="assistant",
        text="Nothing happens [1].",
        covered=True,
        reuse_key=answer.reuse_key("splashes"),
    )
    MessageCitation.objects.create(
        message=out, article=version.articles.get(number="2.1"), position=1, label="2.1"
    )
    Feedback.objects.create(message=out, comment="Faux")
    return out


def test_replay_asks_claude_again_and_keeps_nothing(
    admin, claude, version, reply
) -> None:
    claude.script = [("Il est exclu", [cite(0, 1)]), (".", [])]
    messages = Message.objects.count()
    response = admin.post(REPLAY, {"question": reply.pk}, format="json")
    assert response.status_code == 200, response.content
    out = response.json()
    assert out["question"] == "splashes"
    assert out["previous_text"] == "Nothing happens [1]."
    assert [c["label"] for c in out["previous_citations"]] == ["2.1"]
    assert out["text"].startswith("Il est exclu")
    assert out["covered"] is True
    assert out["citations"][0]["label"]
    # No reuse of the stored answer: Claude was asked, with the answer's prompt.
    assert len(claude.calls) == 1
    assert claude.calls[0]["system"] == answer.CACHED_SYSTEM
    assert "splashes" in claude.question
    # Nothing stored, nobody's quota used; the call is billed as a replay.
    assert Message.objects.count() == messages
    assert not DailyUsage.objects.exists()
    usage = AIUsage.objects.get(model="m")
    assert (usage.kind, usage.user.is_superuser, usage.question) == (
        "replay",
        True,
        None,
    )


def test_replay_from_a_report(admin, claude, version, reply) -> None:
    feedback = reply.feedback
    response = admin.post(REPLAY, {"feedback": feedback.pk}, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["question"] == "splashes"


def test_replay_suggests_the_validated_interpretations_articles(
    admin, claude, version, reply
) -> None:
    rule = version.articles.get(number="2.2")
    note = save_interpretation(
        Interpretation(title="t", text="x", source_message=reply), [rule]
    )
    draft = save_interpretation(
        Interpretation(title="d", text="d", status="draft", source_message=reply),
        [version.articles.get(number="2.1")],
    )
    assert note.pk and draft.pk
    out = admin.post(REPLAY, {"question": reply.pk}, format="json").json()
    assert out["expected"] == {"wa": ["2.2"]}


def test_replay_without_any_passage_is_not_covered(admin, claude, reply) -> None:
    # No rulebook in force at all.
    reply.citations.all().delete()
    from apps.rules.models import RuleVersion

    RuleVersion.objects.update(active=False)
    out = admin.post(REPLAY, {"question": reply.pk}, format="json").json()
    assert out["covered"] is False
    assert claude.calls == []


def test_replay_is_for_the_superadmin_only(reply) -> None:
    user = client_for(make_user("p@x.be"))
    assert user.post(REPLAY, {"question": reply.pk}, format="json").status_code == 403


def test_an_eval_case_is_stored_and_listed(admin, admin_user, reply) -> None:
    body = {
        "question": "splashes",
        "language": "en",
        "articles": {"wa": ["2.1", "2.1", " 2.2 "]},
        "message": reply.pk,
    }
    response = admin.post(CASES, body, format="json")
    assert response.status_code == 201, response.content
    case = EvalCase.objects.get()
    assert case.articles == {"wa": ["2.1", "2.2"]}
    assert case.created_by == admin_user
    listed = admin.get(CASES).json()
    assert [c["question"] for c in listed["results"]] == ["splashes"]
    assert admin.delete(f"{CASES}{case.pk}/").status_code == 204


@pytest.mark.parametrize(
    "articles",
    [[], {"": ["2.1"]}, {"wa": "2.1"}, {"wa": [""]}, "x"],
)
def test_an_eval_case_is_checked(admin, articles) -> None:
    body = {"question": "q", "articles": articles}
    assert admin.post(CASES, body, format="json").status_code == 400


def test_an_out_of_scope_case_has_no_article(admin) -> None:
    body = {"question": "the weather?", "articles": {}}
    assert admin.post(CASES, body, format="json").status_code == 201


def test_run_eval_reads_the_cases_of_the_database_too(version, tmp_path) -> None:
    file = tmp_path / "q.yaml"
    file.write_text("- {question: article 2.2, articles: ['2.2']}\n", encoding="utf-8")
    EvalCase.objects.create(question="article 2.1", articles={"wa": ["2.1"]})
    out = io.StringIO()
    call_command("run_eval", str(file), stdout=out)
    assert "article 2.1" not in out.getvalue()
    out = io.StringIO()
    call_command("run_eval", str(file), "--from-db", stdout=out)
    report = out.getvalue()
    assert "| article 2.1 | wa 2.1 |" in report
    assert "| article 2.2 | 2.2 |" in report
