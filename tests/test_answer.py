"""Answers from the official texts only (fake Claude, no paid call)."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import anthropic
import httpx2
import pytest

from apps.ai import client
from apps.ai.models import AIUsage
from apps.api.errors import ServiceError
from apps.chat import answer
from apps.chat.models import Conversation, Message
from apps.chat.passages import MAX_PASSAGE, passages
from apps.rules.models import Interpretation, RuleSource
from apps.rules.services import activate, import_rules
from apps.search.models import EMBEDDING_DIMENSIONS
from apps.search.search import Hit
from tests.factories import make_user

RULES = """# 1 THE FIELD

1.1 The goal posts must be:

1.1.1 white; and

1.1.2 rigid.

# 2 FOULS

2.1 A player who splashes is excluded.

2.2 A player who kicks is sent off.
"""


def cite(document: int, start: int, end: int | None = None) -> NS:
    return NS(
        type="content_block_location",
        document_index=document,
        start_block_index=start,
        end_block_index=start + 1 if end is None else end,
        cited_text="",
    )


class FakeClaude:
    """Plays `script`: (text, citations) blocks, then the stop reason."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.script: list[tuple[str, list[NS]]] = [("Oui.", [cite(0, 0)])]
        self.stop = "end_turn"
        self.error: Exception | None = None
        self.beta = NS(messages=NS(stream=self.stream))

    def stream(self, **kw: Any) -> FakeClaude:
        self.calls.append(kw)
        return self

    def __enter__(self) -> Any:
        return self.events()

    def __exit__(self, *_exc: Any) -> None: ...

    def events(self) -> Any:
        usage = NS(input_tokens=100, output_tokens=1)
        yield NS(type="message_start", message=NS(model="m", usage=usage))
        if self.error:
            raise self.error
        yield NS(type="content_block_stop", content_block=NS(type="thinking"))
        for text, citations in self.script:
            for word in text.split(" "):
                yield NS(type="text", text=word + " ")
            block = NS(type="text", citations=citations or None)
            yield NS(type="content_block_stop", content_block=block)
        usage = NS(input_tokens=100, output_tokens=20)
        message = NS(model="m", usage=usage, stop_reason=self.stop)
        yield NS(type="message_stop", message=message)

    @property
    def documents(self) -> list[dict[str, Any]]:
        return self.calls[-1]["messages"][-1]["content"][:-1]


@pytest.fixture(autouse=True)
def claude(monkeypatch, settings, db):
    fake = FakeClaude()
    settings.ANTHROPIC_API_KEY = "k"
    monkeypatch.setattr(client, "_client", lambda: fake)

    def embed(texts: list[str], input_type: str, user: Any = None) -> Any:
        # Every passage at the same distance of every question: only words count.
        side = 1 if input_type == "document" else 2
        return [[float(i == side) for i in range(EMBEDDING_DIMENSIONS)] for _ in texts]

    monkeypatch.setattr("apps.rules.services.embed", embed)
    monkeypatch.setattr("apps.search.search.embed", embed)
    return fake


@pytest.fixture
def version():
    source = RuleSource.objects.create(slug="wa", name="World Aquatics")
    out = import_rules(
        source, edition="2030", language="en", data=RULES.encode(), name="x.md"
    ).version
    activate(out)
    return out


@pytest.fixture
def conversation(db):
    return Conversation.objects.create(user=make_user("u@x.be"))


def ask(conversation, question="splashes") -> list[tuple[str, Any]]:
    return list(answer.ask(conversation, question))


def answered(conversation) -> Message:
    return conversation.messages.filter(role="assistant").latest("pk")


def test_the_answer_streams_and_cites_the_exact_article(
    version, conversation, claude
) -> None:
    claude.script = [("Il est exclu", [cite(0, 1)]), (". Voilà.", [])]
    events = ask(conversation)
    assert events[0] == ("start", {"conversation": conversation.pk})
    assert events[1] == ("delta", {"text": "Il "})
    message = answered(conversation)
    assert events[-1] == ("done", {"message": message.pk})
    text = "".join(d["text"] for kind, d in events if kind == "delta")
    assert message.text == text.strip() == "Il est exclu [1]. Voilà."
    assert message.covered is True
    citation = message.citations.get()
    assert citation.article.number == "2.1"
    assert citation.label == "World Aquatics 2030, article 2.1"
    assert citation.quote == "2.1\nA player who splashes is excluded."


def test_citations_are_numbered_once_per_article(version, conversation, claude) -> None:
    claude.script = [("A", [cite(0, 1)]), ("B", [cite(0, 2), cite(0, 1)]), ("C", [])]
    ask(conversation)
    message = answered(conversation)
    assert message.text == "A [1]B [2][1]C"
    assert [c.position for c in message.citations.all()] == [1, 2]


def test_a_citation_of_several_blocks_names_each(version, conversation, claude) -> None:
    claude.script = [("A", [cite(0, 1, 3)])]
    ask(conversation)
    numbers = [c.article.number for c in answered(conversation).citations.all()]
    assert numbers == ["2.1", "2.2"]


def test_an_impossible_citation_is_ignored(version, conversation, claude) -> None:
    claude.script = [("A", [cite(9, 0), cite(0, 50), NS(type="char_location")])]
    ask(conversation)
    assert answered(conversation).covered is False


def test_an_answer_without_citation_is_not_covered(
    version, conversation, claude
) -> None:
    claude.script = [("Je pense que oui.", [])]
    ask(conversation)
    assert answered(conversation).covered is False


def test_nothing_found_never_calls_claude(version, conversation, claude) -> None:
    ask(conversation, "tiramisu")
    message = answered(conversation)
    assert (message.text, message.covered) == (answer.NOT_COVERED["fr"], False)
    assert not claude.calls and not AIUsage.objects.exists()


def test_claude_answers_in_the_language_of_the_question(
    version, conversation, claude
) -> None:
    ask(conversation)
    system = str(claude.calls[-1]["system"])
    assert "en français" not in system
    assert "langue de la question" in system


@pytest.mark.parametrize(
    ("ui", "start"), [("en", "This question"), ("nl", "Deze vraag"), ("fr", "Cette")]
)
def test_not_covered_speaks_the_reader_s_language(version, db, ui, start) -> None:
    conversation = Conversation.objects.create(
        user=make_user(f"{ui}@x.be", ui_language=ui)
    )
    ask(conversation, "tiramisu")
    assert answered(conversation).text.startswith(start)


def test_claude_reads_the_article_among_its_siblings(
    version, conversation, claude
) -> None:
    ask(conversation, "rigid")
    document = claude.documents[0]
    assert document["citations"] == {"enabled": True}
    assert document["title"] == "World Aquatics 2030"
    assert [b["text"] for b in document["source"]["content"]] == [
        "1 THE FIELD",
        "1.1\nThe goal posts must be:",
        "1.1.1\nwhite; and",
        "1.1.2\nrigid.",
    ]


def test_passages_do_not_repeat_and_stay_short(version) -> None:
    articles = {a.number: a for a in version.articles.all()}
    both = [Hit(version, 1, articles["1.1.1"]), Hit(version, 1, articles["1.1.2"])]
    assert len(passages(both)) == 1
    articles["1.1.1"].text = "x" * MAX_PASSAGE
    articles["1.1.1"].save()
    [passage] = passages([Hit(version, 1, articles["1.1.2"])])
    assert [b.article.number for b in passage.blocks] == ["1.1.2"]
    assert passage.context.endswith("1 THE FIELD\n1.1 The goal posts must be:")
    [passage] = passages([Hit(version, 1, articles["1"])])
    assert [b.article.number for b in passage.blocks] == ["1", "1.1"]


def test_interpretations_follow_their_article(version, conversation, claude) -> None:
    note = Interpretation.objects.create(
        article=version.articles.get(number="2.1"), title="Case 7", text="Twice."
    )
    claude.script = [("A", [cite(0, 2)])]
    ask(conversation)
    citation = answered(conversation).citations.get()
    assert (citation.interpretation, citation.article) == (note, None)
    assert citation.label == "World Aquatics 2030, article 2.1 (Case 7)"


def test_a_follow_up_knows_what_came_before(version, conversation, claude) -> None:
    ask(conversation, "splashes")
    ask(conversation, "et deux fois ?")
    sent = claude.calls[-1]["messages"]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert (sent[0]["content"], sent[1]["content"]) == ("splashes", "Oui. ")
    assert sent[2]["content"][-1] == {"type": "text", "text": "et deux fois ?"}
    assert "splashes" in claude.documents[0]["source"]["content"][1]["text"]


def test_the_cost_is_recorded(version, conversation) -> None:
    ask(conversation)
    usage = AIUsage.objects.get(kind="ask")
    assert (usage.input_tokens, usage.output_tokens) == (100, 20)
    assert (usage.outcome, usage.user) == ("ok", conversation.user)


def test_a_refusal_is_an_error_and_is_still_billed(
    version, conversation, claude
) -> None:
    claude.stop = "refusal"
    assert ask(conversation)[-1] == ("error", {"code": "ai_refused"})
    assert AIUsage.objects.get().outcome == "refused"


def _error(kind: Any, status: int) -> Exception:
    request = httpx2.Request("POST", "https://x")
    return kind("secret", response=httpx2.Response(status, request=request), body=None)


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda: _error(anthropic.AuthenticationError, 401), "ai_not_configured"),
        (lambda: _error(anthropic.RateLimitError, 429), "ai_unavailable"),
        (lambda: RuntimeError("boom"), "server_error"),
    ],
)
def test_a_failure_is_coded_and_leaves_no_trace(
    version, conversation, claude, make, code
) -> None:
    claude.error = make()
    assert ask(conversation)[-1] == ("error", {"code": code})
    assert not Conversation.objects.exists()


def test_a_failure_keeps_the_earlier_messages(version, conversation, claude) -> None:
    ask(conversation)
    claude.error = RuntimeError("boom")
    ask(conversation)
    assert conversation.messages.count() == 2


def test_a_reader_who_leaves_is_billed_without_a_trace(version, conversation) -> None:
    events = answer.ask(conversation, "splashes")
    for _ in range(2):
        next(events)
    events.close()
    assert AIUsage.objects.get().outcome == "aborted"
    assert not Message.objects.exists()


def test_no_key_is_a_clear_error(settings) -> None:
    settings.ANTHROPIC_API_KEY = ""
    with pytest.raises(ServiceError) as exc:
        next(client.stream(system="", messages=[], user=None, kind="ask"))
    assert exc.value.code == "ai_not_configured"


def test_an_answer_that_never_ends_is_cut(
    version, conversation, claude, settings
) -> None:
    settings.ANSWER_MAX_SECONDS = -1
    assert ask(conversation)[-1] == ("error", {"code": "ai_unavailable"})
    assert AIUsage.objects.get().outcome == "error"


def test_the_database_connection_is_not_held_while_claude_writes(
    version, conversation, claude, monkeypatch
) -> None:
    closed: list[int] = []
    monkeypatch.setattr(
        answer, "_release_connection", lambda: closed.append(len(claude.calls))
    )
    ask(conversation)
    assert closed == [0]  # once, before the call
