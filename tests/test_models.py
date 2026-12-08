"""Database rules of the corpus and the conversations (PostgreSQL + pgvector)."""

from __future__ import annotations

from typing import Any

import pytest
from django.db import IntegrityError, transaction
from pgvector.django import CosineDistance

from apps.ai.models import AIUsage
from apps.chat.models import Conversation, Feedback, Message, MessageCitation
from apps.rules.models import Interpretation, RuleArticle, RuleSource, RuleVersion
from apps.search.models import EMBEDDING_DIMENSIONS, Chunk, GlossaryTerm
from tests.factories import make_user

pytestmark = pytest.mark.django_db


def _source(slug: str = "wa") -> RuleSource:
    return RuleSource.objects.get_or_create(slug=slug, defaults={"name": slug})[0]


def _version(edition: str = "2025", **kw: Any) -> RuleVersion:
    kw.setdefault("state", RuleVersion.READY)
    kw.setdefault("language", "en")
    kw.setdefault("source", _source())
    return RuleVersion.objects.create(edition=edition, **kw)


def _article(version: RuleVersion, number: str = "1.1", **kw: Any) -> RuleArticle:
    return RuleArticle.objects.create(
        version=version, number=number, position=1, text="Text", **kw
    )


def _refused(fn: Any, *args: Any, **kw: Any) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        fn(*args, **kw)


def _vector(index: int) -> list[float]:
    return [1.0 if i == index else 0.0 for i in range(EMBEDDING_DIMENSIONS)]


def test_one_active_version_per_source_and_language() -> None:
    _version("2022", active=True)
    _refused(_version, "2025", active=True)
    _version("2025")
    _version("2025", language="fr", active=True)
    _version("2025", source=_source("be"), active=True)


@pytest.mark.parametrize("state", ["importing", "failed"])
def test_only_a_ready_version_can_be_active(state) -> None:
    _refused(_version, state=state, active=True)


def test_edition_is_unique_and_dates_are_in_order() -> None:
    _version("2025")
    _refused(_version, "2025")
    _refused(_version, "x", valid_from="2025-01-01", valid_to="2024-01-01")


def test_article_number_is_unique_in_a_version_only() -> None:
    first = _version("2022")
    _article(first)
    _refused(_article, first)
    _article(_version("2025"))


def test_chunk_belongs_to_exactly_one_text() -> None:
    article = _article(_version())
    note = Interpretation.objects.create(article=article, title="n", text="t")
    _refused(Chunk.objects.create, text="x", text_hash="h")
    _refused(
        Chunk.objects.create,
        article=article,
        interpretation=note,
        text="x",
        text_hash="h",
    )
    Chunk.objects.create(article=article, text="x", text_hash="h")
    _refused(Chunk.objects.create, article=article, text="y", text_hash="h2")


def test_vector_search_orders_by_distance() -> None:
    version = _version()
    for i in range(3):
        Chunk.objects.create(
            article=_article(version, str(i)),
            text=str(i),
            text_hash=str(i),
            embedding=_vector(i),
        )
    best = Chunk.objects.order_by(CosineDistance("embedding", _vector(1))).first()
    assert best is not None and best.text == "1"


def test_glossary_term_is_unique_whatever_the_case() -> None:
    GlossaryTerm.objects.create(term_fr="Exclusion", terms_en=["exclusion foul"])
    _refused(GlossaryTerm.objects.create, term_fr="exclusion", terms_en=["x"])


def test_history_survives_the_deletion_of_a_version() -> None:
    version = _version()
    conversation = Conversation.objects.create(user=make_user("u@x.be"))
    answer = Message.objects.create(
        conversation=conversation, role="assistant", text="a", covered=True
    )
    MessageCitation.objects.create(
        message=answer, article=_article(version), position=0, label="WA 1.1", quote="q"
    )
    version.delete()
    citation = answer.citations.get()
    assert (citation.article, citation.label, citation.quote) == (None, "WA 1.1", "q")


def test_covered_is_for_answers_only() -> None:
    conversation = Conversation.objects.create(user=make_user("u@x.be"))
    _refused(
        Message.objects.create,
        conversation=conversation,
        role="user",
        text="q",
        covered=True,
    )


def test_deleting_an_account_deletes_its_conversations_not_the_costs() -> None:
    user = make_user("u@x.be")
    conversation = Conversation.objects.create(user=user)
    answer = Message.objects.create(
        conversation=conversation, role="assistant", text="a"
    )
    Feedback.objects.create(message=answer, comment="wrong")
    usage = AIUsage.objects.create(user=user, kind="ask", outcome="ok")
    user.delete()
    assert not Conversation.objects.exists() and not Feedback.objects.exists()
    usage.refresh_from_db()
    assert usage.user is None
