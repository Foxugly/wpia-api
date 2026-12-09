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
from apps.rules.models import RuleSource
from apps.rules.services import activate, import_rules
from apps.search.models import EMBEDDING_DIMENSIONS
from apps.search.search import Hit
from tests.factories import make_note, make_user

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
        content = self.calls[-1]["messages"][-1]["content"]
        return [block for block in content if block["type"] == "document"]

    @property
    def question(self) -> str:
        """The text sent after the documents: the question, then the reminder."""
        content = self.calls[-1]["messages"][-1]["content"]
        return "\n".join(b["text"] for b in content if b["type"] == "text")


@pytest.fixture(autouse=True)
def claude(monkeypatch, settings, db):
    fake = FakeClaude()
    settings.ANTHROPIC_API_KEY = "k"
    monkeypatch.setattr(client, "_client", lambda: fake)

    def embed(texts: list[str], input_type: str, **_kw: Any) -> Any:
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
    note = make_note(version.articles.get(number="2.1"), title="Case 7", text="Twice.")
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
    assert {"type": "text", "text": "et deux fois ?"} in sent[2]["content"]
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


# Several rulebooks: Belgium (FRBN, in French) and international (World Aquatics).

BELGIAN = """# 1 LE TERRAIN

1.1 Les poteaux de but doivent etre blancs.

# 2 LES FAUTES

2.1 Le joueur qui eclabousse est exclu pendant 10 secondes.

2.2 Le joueur qui donne un coup de pied est expulse.
"""


@pytest.fixture
def belgian(version):
    source = RuleSource.objects.create(slug="frbn", name="FRBN", priority=10)
    out = import_rules(
        source, edition="2030", language="fr", data=BELGIAN.encode(), name="b.md"
    ).version
    activate(out)
    return out


def test_the_same_article_is_read_in_each_rulebook(
    version, belgian, conversation, claude
) -> None:
    # French words: only the Belgian text matches them.
    ask(conversation, "eclabousse")
    read = {
        (d["title"], b["text"].split("\n")[0])
        for d in claude.documents
        for b in d["source"]["content"]
    }
    assert ("FRBN 2030", "2.1") in read
    assert ("World Aquatics 2030", "2.1") in read


def test_the_same_article_is_not_read_twice(version, belgian) -> None:
    from apps.search.search import counterparts

    fr = belgian.articles.get(number="2.1")
    en = version.articles.get(number="2.1")
    hits = [Hit(belgian, 1, fr), Hit(version, 0.5, en)]
    assert counterparts(hits) == hits


def test_an_appendix_has_its_counterpart_whatever_its_name(version, belgian) -> None:
    from apps.rules.models import RuleArticle
    from apps.search.search import counterparts

    fr = RuleArticle.objects.create(
        version=belgian, number="Annexe 3, 1.2", position=90, text="a"
    )
    en = RuleArticle.objects.create(
        version=version, number="Appendix 3, 1.2", position=90, text="b"
    )
    assert [h.article for h in counterparts([Hit(belgian, 1, fr)])] == [fr, en]


def test_the_counterparts_are_only_for_the_best_hits(version, belgian) -> None:
    from apps.search.search import counterparts

    fr = {a.number: a for a in belgian.articles.all()}
    hits = [Hit(belgian, 1, fr[n]) for n in ("1", "1.1", "2")]
    assert len(counterparts(hits, top=1)) == 4


def test_the_answer_says_where_the_rulebooks_differ(
    version, conversation, claude
) -> None:
    ask(conversation)
    system = claude.calls[-1]["system"]
    text = system[0]["text"]
    assert "En Belgique (FRBN)" in text and "au niveau international" in text
    assert "ne mentionne pas World Aquatics" in text


# Cost.


def test_the_system_prompt_is_cached(version, conversation, claude) -> None:
    ask(conversation)
    [system] = claude.calls[-1]["system"]
    assert system["cache_control"] == {"type": "ephemeral"}
    # The documents and the question change every time: never cached.
    assert "cache_control" not in str(claude.calls[-1]["messages"])


def other_conversation() -> Conversation:
    return Conversation.objects.create(
        user=make_user(f"{Conversation.objects.count()}@x.be")
    )


def test_the_same_first_question_reuses_the_answer(
    version, conversation, claude
) -> None:
    claude.script = [("Il est exclu", [cite(0, 1)])]
    ask(conversation, "Splashes?")
    first = answered(conversation)
    second = other_conversation()
    events = ask(second, "  splashes  ")
    assert len(claude.calls) == 1
    copy = answered(second)
    assert events[-1] == ("done", {"message": copy.pk})
    # Streamed word by word like any answer: nothing tells it was asked before.
    deltas = [d["text"] for kind, d in events if kind == "delta"]
    assert deltas == ["Il ", "est ", "exclu ", "[1]"]
    assert (copy.text, copy.covered, copy.reused) == (first.text, True, True)
    assert [
        (c.article, c.position, c.label, c.quote) for c in copy.citations.all()
    ] == [(c.article, c.position, c.label, c.quote) for c in first.citations.all()]
    # The question is kept, and nothing was billed for the copy.
    assert [m.role for m in second.messages.all()] == ["user", "assistant"]
    assert AIUsage.objects.count() == 1


def test_a_copy_is_never_copied(version, conversation, claude) -> None:
    ask(conversation)
    ask(other_conversation())
    Message.objects.filter(reused=False, role="assistant").delete()
    ask(other_conversation())
    assert len(claude.calls) == 2


@pytest.mark.parametrize("question", ["splashes", "Splashes!", "SPLASHES ?"])
def test_case_spaces_and_punctuation_do_not_matter(question) -> None:
    assert answer._normalise(question) == "splashes"


def test_a_different_question_is_answered(version, conversation, claude) -> None:
    ask(conversation, "splashes")
    ask(other_conversation(), "splashes twice")
    assert len(claude.calls) == 2


def test_a_follow_up_is_always_answered(version, conversation, claude) -> None:
    ask(conversation)
    ask(conversation, "kicks")
    later = other_conversation()
    ask(later, "kicks")
    assert len(claude.calls) == 3  # « kicks » first came as a follow-up


def test_a_reported_answer_is_not_reused(version, conversation, claude) -> None:
    from apps.chat.models import Feedback

    ask(conversation)
    copy = other_conversation()
    ask(copy)
    Feedback.objects.create(message=answered(copy))  # on a copy: on the answer
    ask(other_conversation())
    assert len(claude.calls) == 2


def test_an_old_answer_is_not_reused(version, conversation, claude) -> None:
    from datetime import timedelta

    from django.utils import timezone

    ask(conversation)
    old = timezone.now() - timedelta(days=answer.REUSE_DAYS, hours=1)
    Message.objects.update(created_at=old)
    ask(other_conversation())
    assert len(claude.calls) == 2


def test_an_answer_that_cites_nothing_is_not_reused(
    version, conversation, claude
) -> None:
    claude.script = [("Je pense que oui.", [])]
    ask(conversation)
    ask(other_conversation())
    assert len(claude.calls) == 2


def test_new_rules_or_interpretations_need_a_new_answer(
    version, conversation, claude
) -> None:
    from apps.rules.services import set_included

    ask(conversation)
    note = make_note(version.articles.get(number="2.1"), title="Case 7", text="Twice.")
    ask(other_conversation())
    note.text = "Three times."
    note.save()
    ask(other_conversation())
    set_included(version.articles.get(number="1.1.1"), True)
    ask(other_conversation())
    version.save()  # imported again, activated again
    ask(other_conversation())
    assert len(claude.calls) == 5
    ask(other_conversation())
    assert len(claude.calls) == 5


def test_another_rulebook_needs_a_new_answer(version, conversation, claude) -> None:
    ask(conversation)
    source = RuleSource.objects.create(slug="frbn", name="FRBN", priority=10)
    belgian = import_rules(
        source, edition="1", language="fr", data=RULES.encode(), name="b.md"
    ).version
    activate(belgian)
    ask(other_conversation())
    assert len(claude.calls) == 2


def test_the_answer_is_in_the_language_of_the_question_only(
    version, conversation, claude
) -> None:
    # Answers came half in French, half in English (French documents, prompt).
    assert "ne mélange jamais" in answer.SYSTEM
    assert "traduis" in answer.SYSTEM
    ask(conversation, "Who splashes?")
    content = claude.calls[-1]["messages"][-1]["content"]
    # After the question, last read: the reminder, whatever the documents' language.
    assert content[-2] == {"type": "text", "text": "Who splashes?"}
    assert content[-1] == {"type": "text", "text": answer.LANGUAGE_REMINDER}
    assert [b["type"] for b in content[:-2]] == ["document"] * (len(content) - 2)
