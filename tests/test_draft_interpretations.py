"""Claude drafts an interpretation from the superadmin's correction (fake Claude,
invented texts); only a validated one is searched and read."""

from __future__ import annotations

import json

import anthropic
import pytest

from apps.ai.models import AIUsage
from apps.chat import answer
from apps.chat.models import Conversation, Feedback, Message, MessageCitation
from apps.chat.passages import passages
from apps.rules.models import Interpretation, RuleSource
from apps.rules.services import activate, import_rules, save_interpretation
from apps.search.search import Hit, search
from tests.factories import client_for, make_admin, make_user
from tests.test_answer import RULES, _error, claude, version  # noqa: F401

pytestmark = pytest.mark.django_db
URL = "/api/v1/admin/interpretations/"
DRAFT = f"{URL}draft/"
#: The Belgian rulebook, invented too, in French.
FRBN = RULES.replace(
    "A player who splashes is excluded.", "Un joueur qui éclabousse sort."
)


@pytest.fixture
def admin():
    return client_for(make_admin())


@pytest.fixture
def frbn(version):  # noqa: F811
    source = RuleSource.objects.create(slug="frbn", name="FRBN", priority=1)
    out = import_rules(
        source, edition="2031", language="fr", data=FRBN.encode(), name="f.md"
    ).version
    activate(out)
    return out


@pytest.fixture
def asked(version):  # noqa: F811
    """A reported answer citing World Aquatics 2.1."""
    user = make_user("player@x.be")
    conversation = Conversation.objects.create(user=user)
    Message.objects.create(conversation=conversation, role="user", text="Splash?")
    reply = Message.objects.create(
        conversation=conversation,
        role="assistant",
        text="Nothing happens [1].",
        covered=True,
    )
    MessageCitation.objects.create(
        message=reply,
        article=version.articles.get(number="2.1"),
        position=1,
        label="2.1",
    )
    Feedback.objects.create(message=reply, comment="Faux")
    return reply


def _reply(claude, **fields):  # noqa: F811
    claude.script = [(json.dumps(fields, ensure_ascii=False), [])]


def _sent(claude) -> str:  # noqa: F811
    content = claude.calls[-1]["messages"][-1]["content"]
    return "\n".join(b["text"] for b in content if b["type"] == "text")


def test_drafted_from_a_question(admin, claude, version, frbn, asked) -> None:  # noqa: F811
    _reply(
        claude,
        version=frbn.pk,
        articles=["2.1", "9.9"],
        title="Éclaboussure",
        text="Le joueur sort.",
    )
    body = {"question": asked.pk, "correction": "Il est exclu."}
    response = admin.post(DRAFT, body, format="json")
    assert response.status_code == 201, response.content
    out = response.json()
    assert (out["status"], out["author"]) == ("draft", "claude")
    note = Interpretation.objects.get(pk=out["id"])
    assert note.version == frbn
    # The unknown number is dropped.
    assert [a.number for a in note.articles.all()] == ["2.1"]
    assert (note.title, note.text) == ("Éclaboussure", "Le joueur sort.")
    assert note.source_message == asked
    # What Claude read: question, answer, correction, the cited article and its
    # counterpart in the other rulebook in force, the versions to choose from.
    sent = _sent(claude)
    for part in (
        "Splash?",
        "Nothing happens",
        "Il est exclu.",
        "A player who splashes is excluded.",
        "Un joueur qui éclabousse sort.",
        f"{frbn.pk}",
    ):
        assert part in sent
    call = claude.calls[-1]
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert AIUsage.objects.get(kind="draft").outcome == "ok"
    # Not handled until validated.
    asked.refresh_from_db()
    assert asked.handled is False


def test_drafted_from_a_report(admin, claude, version, frbn, asked) -> None:  # noqa: F811
    _reply(claude, version=version.pk, articles=["2.1"], title="t", text="x")
    body = {"feedback": asked.feedback.pk, "correction": "Exclu."}
    response = admin.post(DRAFT, body, format="json")
    assert response.status_code == 201, response.content
    assert Interpretation.objects.get().version == version


def test_an_unknown_version_or_article_falls_back_to_the_cited_ones(
    admin,
    claude,  # noqa: F811
    version,  # noqa: F811
    asked,
) -> None:
    _reply(claude, version=99999, articles=["7.7"], title="t", text="x")
    body = {"question": asked.pk, "correction": "Exclu."}
    assert admin.post(DRAFT, body, format="json").status_code == 201
    note = Interpretation.objects.get()
    assert note.version == version
    assert [a.number for a in note.articles.all()] == ["2.1"]


def test_no_article_at_all_is_refused(admin, claude, version, asked) -> None:  # noqa: F811
    asked.citations.all().delete()
    _reply(claude, version=version.pk, articles=["7.7"], title="t", text="x")
    body = {"question": asked.pk, "correction": "Exclu."}
    response = admin.post(DRAFT, body, format="json")
    assert response.status_code == 400
    assert response.json()["code"] == "draft_without_article"
    assert not Interpretation.objects.exists()


def test_claude_errors_are_coded(admin, claude, version, asked) -> None:  # noqa: F811
    body = {"question": asked.pk, "correction": "Exclu."}
    claude.error = _error(anthropic.RateLimitError, 429)
    response = admin.post(DRAFT, body, format="json")
    assert response.status_code == 502
    assert response.json()["code"] == "ai_unavailable"
    claude.error = None
    claude.script = [("not json", [])]
    response = admin.post(DRAFT, body, format="json")
    assert response.json()["code"] == "ai_bad_output"
    claude.stop = "refusal"
    _reply(claude, version=version.pk, articles=["2.1"], title="t", text="x")
    assert admin.post(DRAFT, body, format="json").json()["code"] == "ai_refused"
    assert not Interpretation.objects.exists()


def test_a_correction_and_one_source_are_required(admin, version, asked) -> None:  # noqa: F811
    for body in (
        {"question": asked.pk, "correction": " "},
        {"correction": "Exclu."},
        {"question": asked.pk, "feedback": asked.feedback.pk, "correction": "x"},
    ):
        assert admin.post(DRAFT, body, format="json").status_code == 400
    # A question, not an answer.
    asking = asked.conversation.messages.get(role="user")
    body = {"question": asking.pk, "correction": "x"}
    assert admin.post(DRAFT, body, format="json").status_code == 404


def test_a_draft_is_neither_searched_nor_read_until_validated(
    admin,
    claude,  # noqa: F811
    version,  # noqa: F811
    asked,
) -> None:
    rule = version.articles.get(number="2.1")
    before = answer.reuse_key("splashes")
    _reply(
        claude, version=version.pk, articles=["2.1"], title="Case 9", text="Juggling."
    )
    body = {"question": asked.pk, "correction": "Exclu."}
    pk = admin.post(DRAFT, body, format="json").json()["id"]
    assert not [h for h in search("juggling") if h.interpretation]
    blocks = [b for p in passages([Hit(version, 1, rule)]) for b in p.blocks]
    assert not [b for b in blocks if b.interpretation]
    assert answer.reuse_key("splashes") == before
    api = client_for(make_user("u@x.be"))
    assert api.get(f"/api/v1/articles/{rule.pk}/").json()["interpretations"] == []
    assert admin.get(URL, {"status": "draft"}).json()["count"] == 1
    assert admin.get(URL, {"status": "validated"}).json()["count"] == 0
    assert admin.get(f"{URL}summary/").json()["drafts"] == 1
    # Edited and validated in one go.
    response = admin.post(f"{URL}{pk}/validate/", {"title": "Case 9b"}, format="json")
    assert response.status_code == 200, response.content
    assert (response.json()["status"], response.json()["title"]) == (
        "validated",
        "Case 9b",
    )
    assert [h for h in search("juggling") if h.interpretation]
    assert answer.reuse_key("splashes") != before
    assert admin.get(f"{URL}summary/").json()["drafts"] == 0
    # The question and its report are handled.
    asked.refresh_from_db()
    assert asked.handled is True
    assert Feedback.objects.get(message=asked).handled is True
    assert admin.post(f"{URL}{pk}/validate/").status_code == 409


def test_an_edited_draft_stays_a_draft(admin, claude, version, asked) -> None:  # noqa: F811
    _reply(claude, version=version.pk, articles=["2.1"], title="Case 9", text="J.")
    body = {"question": asked.pk, "correction": "Exclu."}
    pk = admin.post(DRAFT, body, format="json").json()["id"]
    response = admin.patch(f"{URL}{pk}/", {"text": "Juggling."}, format="json")
    assert response.json()["status"] == "draft"
    assert not [h for h in search("juggling") if h.interpretation]


def test_written_by_the_superadmin_it_is_validated(admin, version) -> None:  # noqa: F811
    rule = version.articles.get(number="2.1")
    body = {"articles": [rule.pk], "title": "t", "text": "t"}
    out = admin.post(URL, body, format="json").json()
    assert (out["status"], out["author"]) == ("validated", "admin")
    # Never to carry over while a draft.
    note = save_interpretation(
        Interpretation(title="d", text="d", status="draft", author="claude"), [rule]
    )
    assert note.chunks.count() == 0


def test_superadmin_only(version, asked) -> None:  # noqa: F811
    body = {"question": asked.pk, "correction": "Exclu."}
    for client in (
        client_for(make_user("u@x.be")),
        client_for(make_admin("b@x.be"), mfa=False),
    ):
        assert client.post(DRAFT, body, format="json").status_code == 403
        assert client.post(f"{URL}1/validate/").status_code == 403
    assert not AIUsage.objects.exists()
