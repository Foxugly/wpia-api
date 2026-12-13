"""Answer a question from the official texts, and only from them.

Claude reads the articles found as documents with native citations: it can only
cite a text it was really given. An answer that cites nothing is « not covered »."""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.ai.client import stream
from apps.api.errors import ServiceError
from apps.chat import citecheck, quota
from apps.chat.models import Conversation, Message, MessageCitation
from apps.chat.passages import Block, Passage, passages
from apps.rules.models import Interpretation
from apps.search.language import question_language
from apps.search.search import (
    LANGUAGE_ORDER,
    Hit,
    counterparts,
    search,
    searched_versions,
)

LOGGER = logging.getLogger(__name__)

#: Said without asking Claude when the search finds nothing, in the reader's language.
NOT_COVERED = {
    "fr": "Cette question n'est pas couverte par le règlement fourni.",
    "nl": "Deze vraag wordt niet behandeld in het verstrekte reglement.",
    "en": "This question is not covered by the rules provided.",
    "it": "Questa domanda non è coperta dal regolamento fornito.",
    "es": "Esta pregunta no está cubierta por el reglamento proporcionado.",
}
#: Earlier messages of the conversation given to Claude.
HISTORY = 6
#: The same first question gets an earlier answer again, if it is this recent.
REUSE_DAYS = 30
MARKER = re.compile(r"\[\d{1,3}\]")
#: An answer cut as it is streamed: each word with the spaces after it.
WORDS = re.compile(r"\s*\S+\s*")

SYSTEM = """\
Tu es l'assistant de référence sur le règlement du water-polo, pour des arbitres, \
des joueurs et des entraîneurs.

Réponds uniquement à partir des documents fournis avec la question. Ce sont les \
textes officiels en vigueur ; n'utilise aucune autre connaissance du water-polo, \
même si tu la crois exacte, car les règles changent d'une édition à l'autre.

Langue : réponds entièrement dans la langue de la question, la dernière posée (sauf \
si l'utilisateur demande une autre langue), quelle que soit la langue des documents, \
de ces consignes ou des réponses précédentes. Une question en anglais reçoit une \
réponse tout en anglais : traduis ce que tu reprends des documents, y compris les \
citations et les termes du règlement, et ne mélange jamais deux langues dans une \
réponse. Seuls les noms propres (FRBN, World Aquatics) et les numéros d'articles \
restent tels quels.

- Commence par la réponse, puis les conditions et exceptions utiles. Reste bref : \
quelques phrases ou une courte liste.
- Cite les documents pour chaque règle que tu énonces. Tu peux nommer les numéros \
d'articles, mais n'écris pas de références entre crochets : le site les ajoute.
- Les règles de la FRBN s'appliquent aux compétitions en Belgique et priment ; une \
disposition « FRBN n » modifie l'article auquel elle se rapporte. Le texte de World \
Aquatics vaut pour les compétitions internationales. Le même article peut t'être \
fourni dans les deux règlements (même numéro) : compare-les sur le point demandé. \
S'ils diffèrent, dis-le explicitement, par exemple « En Belgique (FRBN)… ; au niveau \
international (World Aquatics)… », en citant les deux. S'ils disent la même chose, \
ne mentionne pas World Aquatics, sauf si la question porte dessus. Le Water Polo 4s \
a ses propres règles.
- Si les documents ne répondent qu'en partie, dis ce qui manque. S'ils ne répondent \
pas, dis simplement que la question n'est pas couverte par le règlement fourni.
- Si la réponse dépend d'un élément que la question ne précise pas, donne les cas.
- Pas de titres ni de tableaux : du texte, des listes simples, et **gras** pour \
l'essentiel.
"""

#: Sent after the question, read last: the documents are mostly in French.
LANGUAGE_REMINDER = (
    "Rappel : réponds exclusivement dans la langue de la question ci-dessus "
    "(pas celle des documents ni de ce rappel), en traduisant ce que tu reprends "
    "des documents ; ne mélange pas les langues."
)

#: The only prefix questions share (the documents and the question differ each
#: time, and the history is sent without its documents): over the model's 512
#: token minimum, it is read from the cache by any question within 5 minutes.
CACHED_SYSTEM = [
    {"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}
]

Event = tuple[str, dict[str, Any]]


def reader_language(question: str, previous: str, user: Any) -> str | None:
    """The edition to search first (SEARCH_READER_LANGUAGE): the question's
    language, else the one before it, else the reader's UI; None: French first."""
    if not settings.SEARCH_READER_LANGUAGE:
        return None
    if found := question_language(question) or question_language(previous):
        return found
    ui = getattr(user, "ui_language", "")
    return ui if ui in LANGUAGE_ORDER else None


def _find(
    question: str,
    previous: str,
    user: Any,
    asked: Message | None,
    language: str | None = None,
) -> list[Hit]:
    hits = search(question, user=user, asked=asked, language=language)
    if previous:
        # « et pour le gardien ? » only makes sense after the question before it.
        both = f"{question}\n{previous}"
        hits = hits[:5] + search(
            both, limit=5, user=user, asked=asked, language=language
        )
    # The same articles in the other rulebook, to say where they differ.
    return counterparts(hits, language=language)


def _normalise(question: str) -> str:
    """Case, spaces and punctuation aside."""
    text = unicodedata.normalize("NFKC", question).casefold()
    text = "".join(" " if unicodedata.category(c)[0] == "P" else c for c in text)
    return " ".join(text.split())


def _state(language: str | None = None) -> list[str]:
    """Changes whenever what an answer is made of changes: the rules in force (a
    sub-article included or not), their interpretations, the prompt, the model;
    `language`: the editions searched (reader_language)."""
    versions = sorted(searched_versions(language), key=lambda v: v.pk)
    out = [settings.ANTHROPIC_MODEL, SYSTEM, LANGUAGE_REMINDER]
    for version in versions:
        included = version.articles.filter(included=True).order_by("pk")
        out.append(
            f"{version.pk} {version.updated_at.isoformat()} "
            f"{list(included.values_list('pk', flat=True))}"
        )
    notes = (
        Interpretation.objects.filter(
            version__in=versions, status=Interpretation.VALIDATED
        )
        .prefetch_related("articles")
        .order_by("pk")
    )
    out += (
        repr((n.pk, sorted(a.pk for a in n.articles.all()), n.title, n.text, n.date))
        for n in notes
    )
    return out


def reuse_key(question: str, language: str | None = None) -> str:
    """Two first questions with this key get the same answer (`language`: the
    editions searched, reader_language)."""
    text = "\n".join([_normalise(question), *_state(language)])
    return hashlib.sha256(text.encode()).hexdigest()


def _reusable(key: str) -> Message | None:
    """A recent answer, written by Claude, that cites the rules and that nobody
    reported (in any of its copies)."""
    if Message.objects.filter(reuse_key=key, feedback__isnull=False).exists():
        return None
    since = timezone.now() - timedelta(days=REUSE_DAYS)
    return (
        Message.objects.filter(
            role=Message.ASSISTANT,
            reuse_key=key,
            reused=False,
            covered=True,
            created_at__gte=since,
        )
        .order_by("-pk")
        .first()
    )


def _copy(conversation: Conversation, original: Message, key: str) -> Message:
    with transaction.atomic():
        message = Message.objects.create(
            conversation=conversation,
            role=Message.ASSISTANT,
            text=original.text,
            covered=original.covered,
            reuse_key=key,
            reused=True,
        )
        MessageCitation.objects.bulk_create(
            MessageCitation(
                message=message,
                article_id=c.article_id,
                interpretation_id=c.interpretation_id,
                position=c.position,
                label=c.label,
                quote=c.quote,
            )
            for c in original.citations.all()
        )
        conversation.save(update_fields=["updated_at"])
    return message


def _document(passage: Passage) -> dict[str, Any]:
    document: dict[str, Any] = {
        "type": "document",
        "source": {
            "type": "content",
            "content": [{"type": "text", "text": b.text} for b in passage.blocks],
        },
        "title": passage.title,
        "citations": {"enabled": True},
    }
    if passage.context:
        document["context"] = passage.context
    return document


def _history(earlier: list[Message]) -> list[dict[str, Any]]:
    return [{"role": m.role, "content": MARKER.sub("", m.text)} for m in earlier]


class _Citations:
    """The blocks an answer relies on, numbered in order of appearance."""

    def __init__(self, read: list[Passage]) -> None:
        self.read = read
        self.found: dict[Any, tuple[Block, str]] = {}

    def numbers(self, citations: list[Any]) -> list[int]:
        out: list[int] = []
        for citation in citations:
            if getattr(citation, "type", "") != "content_block_location":
                continue
            if not 0 <= citation.document_index < len(self.read):
                continue
            blocks = self.read[citation.document_index].blocks
            for block in blocks[citation.start_block_index : citation.end_block_index]:
                # The official text itself, never a copy by the model.
                self.found.setdefault(block.key, (block, block.text))
                number = list(self.found).index(block.key) + 1
                if number not in out:
                    out.append(number)
        return out

    def rows(self, message: Message | None = None) -> list[MessageCitation]:
        """The citations, unsaved."""
        return [
            MessageCitation(
                message=message,
                article=None if block.interpretation else block.article,
                interpretation=block.interpretation,
                position=position,
                label=block.label,
                quote=quote,
            )
            for position, (block, quote) in enumerate(self.found.values(), 1)
        ]

    def save(self, message: Message) -> None:
        MessageCitation.objects.bulk_create(self.rows(message))


def _release_connection() -> None:
    """Claude may write for minutes: PostgreSQL's few connections are shared by the
    whole box. Django opens a new one when the answer is saved."""
    if not connection.in_atomic_block:
        connection.close()


def _write(
    read: list[Passage],
    earlier: list[Message],
    question: str,
    user: Any,
    citations: _Citations,
    asked: Message | None,
    kind: str = "ask",
) -> Iterator[str]:
    """The answer, piece by piece, with a [n] after each cited sentence (`kind`:
    of its AIUsage row)."""
    content = [
        *map(_document, read),
        {"type": "text", "text": question},
        {"type": "text", "text": LANGUAGE_REMINDER},
    ]
    messages = [*_history(earlier), {"role": "user", "content": content}]
    _release_connection()
    for event in stream(
        system=CACHED_SYSTEM, messages=messages, user=user, kind=kind, asked=asked
    ):
        if event.type == "text":
            yield event.text
        elif event.type == "content_block_stop" and event.content_block.type == "text":
            numbers = citations.numbers(event.content_block.citations or [])
            if numbers:
                yield "".join(f"[{n}]" for n in numbers)


def _save(
    conversation: Conversation,
    text: str,
    citations: _Citations,
    key: str,
    unread: list[str],
) -> Message:
    with transaction.atomic():
        message = Message.objects.create(
            conversation=conversation,
            role=Message.ASSISTANT,
            text=text,
            covered=bool(citations.found),
            reuse_key=key,
            unread_citations=unread,
        )
        citations.save(message)
        conversation.save(update_fields=["updated_at"])
    return message


def ask(
    conversation: Conversation, question: str, day: date | None = None
) -> Iterator[Event]:
    """`delta`s, then `done`; or `error`, which leaves no trace of the question.

    `day`: the question was taken from the quota (apps.chat.quota) that day; a
    server failure before any text gives it back, a reader who leaves does not."""
    user = conversation.user
    earlier = list(conversation.messages.order_by("-pk")[:HISTORY])[::-1]
    previous = next((m.text for m in earlier[::-1] if m.role == Message.USER), "")
    asked = Message.objects.create(
        conversation=conversation, role=Message.USER, text=question
    )
    answered: Message | None = None
    #: What the reader already got: once something was shown, the question is used.
    pieces: list[str] = []
    try:
        yield "start", {"conversation": conversation.pk}
        # A first question only: a follow-up depends on what came before.
        language = reader_language(question, previous, user)
        key = "" if earlier else reuse_key(question, language)
        if key and (original := _reusable(key)):
            # No call: still a question of the day (apps.chat.quota). Word by word,
            # as Claude writes: the reader must not learn someone else asked it.
            for piece in WORDS.findall(original.text):
                pieces.append(piece)
                yield "delta", {"text": piece}
            answered = _copy(conversation, original, key)
            yield "done", {"message": answered.pk}
            return
        read = passages(_find(question, previous, user, asked, language))
        citations = _Citations(read)
        source = (
            _write(read, earlier, question, user, citations, asked)
            if read
            else [NOT_COVERED.get(user.ui_language, NOT_COVERED["fr"])]
        )
        for piece in source:
            pieces.append(piece)
            yield "delta", {"text": piece}
        text = "".join(pieces).strip()
        if not text:
            raise ServiceError("ai_bad_output", "The AI returned nothing.", 502)
        # The whole answer was shown: checked by program, never failing.
        unread = citecheck.check(text, read) if read else []
        answered = _save(conversation, text, citations, key, unread)
        yield "done", {"message": answered.pk}
    except ServiceError as exc:
        if day and not pieces:
            quota.give_back(user, day)
        yield "error", {"code": exc.code}
    except Exception:
        # The response has started: an error page is no longer possible.
        LOGGER.exception("Answering failed")
        if day and not pieces:
            quota.give_back(user, day)
        yield "error", {"code": "server_error"}
    finally:
        # Failed, or the reader left: asking again starts clean.
        if answered is None:
            asked.delete()
            if not conversation.messages.exists():
                conversation.delete()
