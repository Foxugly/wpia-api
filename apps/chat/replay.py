"""« Rejouer la question »: an answer asked again by the superadmin, after a
correction, to compare with the one given.

The same pipeline as a real answer (`apps.chat.answer`: search, passages, the
answer's prompt, its earlier messages), but never a stored answer reused,
nothing saved, no one's quota used; the call is billed as `replay`."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from django.db.models import Q

from apps.api.errors import ServiceError
from apps.chat import answer
from apps.chat.models import Message, MessageCitation
from apps.chat.passages import passages
from apps.rules.models import Interpretation

KIND = "replay"


@dataclass
class Replayed:
    question: str
    previous_text: str
    previous_citations: list[MessageCitation]
    text: str
    covered: bool
    citations: list[MessageCitation]
    #: Source slug > article numbers of the validated interpretations drafted
    #: from this answer: what a test case would expect.
    expected: dict[str, list[str]] = field(default_factory=dict)


def _asked(reply: Message) -> Message | None:
    return (
        Message.objects.filter(
            conversation=reply.conversation_id, role=Message.USER, pk__lt=reply.pk
        )
        .order_by("-pk")
        .first()
    )


def expected(reply: Message) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    notes = (
        Interpretation.objects.filter(
            source_message=reply, status=Interpretation.VALIDATED
        )
        .select_related("version__source")
        .prefetch_related("articles")
        .order_by("pk")
    )
    for note in notes:
        numbers = out.setdefault(note.version.source.slug, [])
        for article in note.ordered_articles():
            if article.number not in numbers:
                numbers.append(article.number)
    return out


def replay(reply: Message, user: Any) -> Replayed:
    """The question `reply` answered, answered again for `user`."""
    asked = _asked(reply)
    if asked is None:
        raise ServiceError("question_gone", "The question of this answer is gone.", 404)
    earlier = list(
        Message.objects.filter(
            conversation=reply.conversation_id, pk__lt=asked.pk
        ).order_by("-pk")[: answer.HISTORY]
    )[::-1]
    previous = next((m.text for m in earlier[::-1] if m.role == Message.USER), "")
    language = answer.reader_language(asked.text, previous, user)
    read = passages(answer._find(asked.text, previous, user, None, language))
    citations = answer._Citations(read)
    if read:
        text = "".join(
            answer._write(read, earlier, asked.text, user, citations, None, kind=KIND)
        ).strip()
    else:
        language = getattr(user, "ui_language", "fr")
        text = answer.NOT_COVERED.get(language, answer.NOT_COVERED["fr"])
    if not text:
        raise ServiceError("ai_bad_output", "The AI returned nothing.", 502)
    return Replayed(
        question=asked.text,
        previous_text=reply.text,
        previous_citations=list(reply.citations.select_related("article")),
        text=text,
        covered=bool(citations.found),
        citations=citations.rows(),
        expected=expected(reply),
    )


def related(note: Interpretation) -> tuple[set[int], set[int]]:
    """The answers replaying would check `note` on: (cited, drafted from).

    Cited: an answer citing one of its rules (the same number in any edition or
    language of its source, or a point included in it) or itself or one of its
    translations. Drafted from: the answers it and its translations were drafted
    from, which only the link tells (a not-covered answer cites nothing)."""
    numbers = [a.number for a in note.articles.all()]
    source = note.version.source_id
    group = (
        Interpretation.objects.filter(group=note.group)
        if note.group
        else Interpretation.objects.filter(pk=note.pk)
    )
    by_rule = Q(article__version__source=source) & (
        Q(article__number__in=numbers) | Q(article__parent__number__in=numbers)
    )
    cited = set(
        MessageCitation.objects.filter(
            by_rule | Q(interpretation__in=group.values("pk"))
        ).values_list("message", flat=True)
    )
    drafted = set(
        group.exclude(source_message=None).values_list("source_message", flat=True)
    )
    return cited, drafted
