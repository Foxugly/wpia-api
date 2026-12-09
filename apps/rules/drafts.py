"""Claude drafts an interpretation from the superadmin's correction of an answer.

The draft is never searched nor read by an answer (`Interpretation.status`) until
the superadmin edits and validates it: Claude only proposes."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from django.db import transaction

from apps.ai.client import structured
from apps.api.errors import ServiceError
from apps.chat.models import Feedback, Message
from apps.rules import history, translate
from apps.rules.models import (
    Interpretation,
    InterpretationRevision,
    RuleArticle,
    RuleVersion,
)
from apps.rules.services import index_interpretation, store_interpretation
from apps.rules.tree import reader, whole_text
from apps.search.search import searched_versions

KIND = "draft"
MARKER = re.compile(r"\[\d{1,3}\]")
LANGUAGE_NAMES = {"fr": "français", "en": "anglais", "nl": "néerlandais"}

SYSTEM = """\
Tu aides l'administrateur d'un assistant sur le règlement du water-polo à corriger \
une réponse fausse ou incomplète. Tu rédiges une interprétation : un court texte \
officieux, rattaché à un ou plusieurs articles d'un règlement, que l'assistant lira \
ensuite avec ces articles pour répondre juste.

Tu reçois la question posée, la réponse donnée par l'assistant, la correction de \
l'administrateur, le texte des articles cités par la réponse (et des articles de \
même numéro dans l'autre règlement en vigueur), et la liste des règlements en \
vigueur avec leur identifiant et leur langue.

- La correction de l'administrateur fait foi : ne la contredis pas, ne la complète \
pas par d'autres connaissances du water-polo. Appuie-toi sur le texte des articles \
fournis pour la formuler.
- Choisis le règlement auquel l'interprétation se rattache (`version` : son \
identifiant) : celui que la correction vise ; par défaut celui de l'article cité \
qui est en cause. Les règles de la FRBN s'appliquent en Belgique, celles de World \
Aquatics au niveau international.
- `articles` : les numéros des articles concernés, tels qu'écrits dans ce \
règlement (par exemple « 21.3 »), un ou plusieurs.
- `title` : un titre court (moins de 120 caractères) qui dit le cas.
- `text` : l'interprétation elle-même, quelques phrases claires et générales (pas \
« l'utilisateur a demandé… »), qui énoncent la règle juste et ses conditions.
- Rédige `title` et `text` dans la langue du règlement choisi (français pour un \
règlement en français), sans titres ni listes à puces.
"""

CACHED_SYSTEM = [
    {"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}
]

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "version": {"type": "integer"},
        "articles": {"type": "array", "items": {"type": "string"}},
        "title": {"type": "string"},
        "text": {"type": "string"},
    },
    "required": ["version", "articles", "title", "text"],
    "additionalProperties": False,
}

TITLE_MAX = 200


def _question(reply: Message) -> str:
    asked = (
        Message.objects.filter(
            conversation=reply.conversation_id, role=Message.USER, pk__lt=reply.pk
        )
        .order_by("-pk")
        .first()
    )
    return asked.text if asked else ""


def _cited(reply: Message) -> list[RuleArticle]:
    """The rules the answer cites (an interpretation cited: its articles)."""
    out: dict[int, RuleArticle] = {}
    for citation in reply.citations.select_related("article", "interpretation"):
        if citation.article:
            articles = [citation.article]
        elif citation.interpretation:
            articles = citation.interpretation.ordered_articles()
        else:
            articles = []
        for article in articles:
            rule = reader(article)
            out.setdefault(rule.pk, rule)
    return list(out.values())


def _with_counterparts(
    cited: list[RuleArticle], versions: list[RuleVersion]
) -> list[RuleArticle]:
    """The cited rules, then those of the same numbers in the other rulebooks."""
    out = {a.pk: a for a in cited}
    numbers = {a.number for a in cited}
    for article in RuleArticle.objects.filter(
        version__in=versions, number__in=numbers
    ).select_related("version__source"):
        rule = reader(article)
        out.setdefault(rule.pk, rule)
    return list(out.values())


def _articles_block(articles: list[RuleArticle]) -> str:
    parts = []
    for article in articles:
        head = f"[{article.version}] {article.number} {article.title}".strip()
        parts.append(f"{head}\n{whole_text(article)}")
    return "\n\n".join(parts) or "(aucun article cité)"


def _versions_block(versions: list[RuleVersion]) -> str:
    return "\n".join(
        f"- version {v.pk} : {v} — langue {LANGUAGE_NAMES.get(v.language, v.language)}"
        for v in versions
    )


def _pick(
    proposed: dict[str, Any], versions: list[RuleVersion], cited: list[RuleArticle]
) -> tuple[RuleVersion, list[RuleArticle]]:
    """The version and articles Claude chose, checked: an unknown version is the
    first cited article's; unknown numbers are dropped, none left: the cited ones."""
    allowed = {v.pk: v for v in versions}
    for article in cited:
        allowed.setdefault(article.version_id, article.version)
    chosen = proposed.get("version")
    version = allowed.get(chosen) if isinstance(chosen, int) else None
    if version is None:
        version = cited[0].version if cited else None
    if version is None:
        raise ServiceError(
            "draft_without_article", "No article to attach the interpretation to."
        )
    numbers = [str(n).strip() for n in proposed.get("articles") or []]
    found = {a.number: a for a in version.articles.filter(number__in=numbers)}
    articles = [found[n] for n in numbers if n in found]
    if not articles:
        articles = [a for a in cited if a.version_id == version.pk]
    if not articles:
        raise ServiceError(
            "draft_without_article", "No article to attach the interpretation to."
        )
    return version, articles


def draft(reply: Message, correction: str, user: Any) -> Interpretation:
    """Ask Claude for an interpretation that corrects `reply`, saved as a draft."""
    versions = searched_versions()
    cited = _cited(reply)
    read = _with_counterparts(cited, versions)
    content = "\n\n".join(
        [
            f"Règlements en vigueur :\n{_versions_block(versions)}",
            f"Articles :\n{_articles_block(read)}",
            f"Question posée :\n{_question(reply)}",
            f"Réponse de l'assistant :\n{MARKER.sub('', reply.text).strip()}",
            f"Correction de l'administrateur :\n{correction}",
        ]
    )
    proposed = structured(
        system=CACHED_SYSTEM,
        messages=[{"role": "user", "content": [{"type": "text", "text": content}]}],
        user=user,
        kind=KIND,
        schema=SCHEMA,
    )
    title = str(proposed.get("title") or "").strip()[:TITLE_MAX]
    text = str(proposed.get("text") or "").strip()
    if not title or not text:
        raise ServiceError("ai_bad_output", "The AI returned an empty draft.", 502)
    _version, articles = _pick(proposed, versions, cited)
    note = Interpretation(
        title=title,
        text=text,
        origin="Claude",
        status=Interpretation.DRAFT,
        author=Interpretation.CLAUDE,
        source_message=reply,
    )
    with transaction.atomic():
        store_interpretation(note, articles)
        history.record(note, InterpretationRevision.CREATE, user)
    return note


def validate(
    note: Interpretation,
    edit: Callable[[Interpretation], Any] | None = None,
    user: Any = None,
) -> Interpretation:
    """The draft (changed by `edit` first, in the same transaction) becomes an
    interpretation the answers read; the answer it was drafted from is handled
    (its report too); the one it is the copy of (apps.rules.carry.propose) is
    carried over."""
    with transaction.atomic():
        note = Interpretation.objects.select_for_update().get(pk=note.pk)
        if note.status != Interpretation.DRAFT:
            raise ServiceError(
                "interpretation_not_draft", "This interpretation is not a draft.", 409
            )
        if edit is not None:
            edit(note)
        note.status = Interpretation.VALIDATED
        note.save(update_fields=["status"])
        if note.source_message_id:
            Message.objects.filter(pk=note.source_message_id).update(handled=True)
            Feedback.objects.filter(message=note.source_message_id).update(handled=True)
        history.record(note, InterpretationRevision.VALIDATE, user)
        for old in Interpretation.objects.filter(carried_to=note):
            history.record(old, InterpretationRevision.CARRY, user)
        # A new translation of one to review: that one takes its text.
        note = translate.merge(note, user)
    index_interpretation(note)
    return note
