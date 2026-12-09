"""Interpretations of a replaced edition: carried over by hand, or archived.

An interpretation is « to carry » while its version is inactive and another
version of the same source and language is active, until it is carried over (a
validated copy on the active version, `carried_to`) or archived. Never
automatic: the rule may have changed. The old one stays on its version, as
history. Claude may propose the copy (`propose`): a draft, linked as
`carried_to`, that carries the old one over only once validated."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from pgvector.django import CosineDistance

from apps.ai.client import structured
from apps.api.errors import ServiceError
from apps.rules import history
from apps.rules.models import (
    Interpretation,
    InterpretationRevision,
    RuleArticle,
    RuleVersion,
)
from apps.rules.services import index_interpretation, store_interpretation
from apps.rules.tree import Included, included_points, reader, whole_text
from apps.search.models import Chunk

CURRENT = "current"
TO_CARRY = "to_carry"
CARRIED = "carried"
ARCHIVED = "archived"
STATES = [CURRENT, TO_CARRY, CARRIED, ARCHIVED]

#: Below this share of words in common, an article of the same number is another
#: rule: articles of similar meaning are proposed too.
REWRITTEN_BELOW = 0.5
#: Articles proposed for one old article, at most.
SUGGESTIONS = 3
KIND = "carry"
TITLE_MAX = 200


def with_replaced(notes: QuerySet[Interpretation]) -> QuerySet[Interpretation]:
    """`replaced`: its version is inactive, another of its rulebook is active."""
    active = RuleVersion.objects.filter(
        active=True,
        source=OuterRef("version__source"),
        language=OuterRef("version__language"),
    )
    return notes.annotate(replaced=Exists(active))


def to_carry(notes: QuerySet[Interpretation]) -> QuerySet[Interpretation]:
    """Not carried over yet: no copy, or only Claude's draft of one."""
    return with_replaced(notes).filter(
        Q(carried_to__isnull=True) | Q(carried_to__status=Interpretation.DRAFT),
        status=Interpretation.VALIDATED,
        replaced=True,
        version__active=False,
        archived_at__isnull=True,
    )


def state(note: Interpretation) -> str:
    if note.carried_to_id and note.carried_to.status == Interpretation.VALIDATED:  # type: ignore[union-attr]
        return CARRIED
    if note.archived_at:
        return ARCHIVED
    replaced = getattr(note, "replaced", None)
    if replaced is None:
        replaced = to_carry(Interpretation.objects.filter(pk=note.pk)).exists()
    if note.status != Interpretation.VALIDATED:
        return CURRENT
    return TO_CARRY if replaced and not note.version.active else CURRENT


def _check(note: Interpretation) -> RuleVersion:
    """The version to carry it to; refused if it is not to carry."""
    if not to_carry(Interpretation.objects.filter(pk=note.pk)).exists():
        raise ServiceError(
            "interpretation_not_to_carry",
            "This interpretation is not on a replaced edition, or is already done.",
            409,
        )
    return RuleVersion.objects.get(
        active=True, source=note.version.source_id, language=note.version.language
    )


def _check_articles(articles: list[RuleArticle], target: RuleVersion) -> None:
    if any(reader(a).version_id != target.pk for a in articles):
        raise ServiceError(
            "carry_wrong_version",
            "Carry an interpretation over to the edition in force only.",
        )


def _drop_proposal(note: Interpretation) -> None:
    """Claude's draft of its copy, if any, is superseded."""
    if note.carried_to_id:
        Interpretation.objects.filter(
            pk=note.carried_to_id, status=Interpretation.DRAFT
        ).delete()
        note.carried_to = None


# --- Articles moved or renumbered -------------------------------------------


@dataclass
class Match:
    """An article of the new edition close in meaning to an old one."""

    article: RuleArticle
    similarity: float


def similar(
    old: RuleArticle,
    target: RuleVersion,
    exclude: set[int] | None = None,
) -> list[Match]:
    """The rules of `target` closest to `old` by the embeddings already stored
    (cosine, like the search): best chunk against chunk, the closest first."""
    model = settings.VOYAGE_MODEL
    vectors = list(
        Chunk.objects.filter(article=reader(old), embedding_model=model)
        .exclude(embedding=None)
        .values_list("embedding", flat=True)
    )
    floor = settings.CARRY_SUGGEST_SIMILARITY
    candidates = (
        Chunk.objects.filter(article__version=target, embedding_model=model)
        .exclude(embedding=None)
        .exclude(article__in=exclude or set())
    )
    best: dict[int, float] = {}
    for vector in vectors:
        rows = (
            candidates.annotate(distance=CosineDistance("embedding", vector))
            .filter(distance__lte=1 - floor)
            .order_by("distance", "pk")
            .values_list("article_id", "distance")[: SUGGESTIONS * 4]
        )
        for article_id, distance in rows:
            best[article_id] = max(best.get(article_id, 0.0), 1 - distance)
    ranked = sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:SUGGESTIONS]
    found = target.articles.in_bulk([pk for pk, _ in ranked])
    return [Match(found[pk], similarity) for pk, similarity in ranked]


def _rewritten(old: RuleArticle, new: RuleArticle) -> bool:
    words = difflib.SequenceMatcher(
        None, f"{old.title} {old.text}".split(), f"{new.title} {new.text}".split()
    )
    return words.ratio() < REWRITTEN_BELOW


# --- Article numbers quoted in the text --------------------------------------

_NUMBER = r"\d{1,3}(?:\.\d{1,3}){0,5}"
#: Not part of a longer number, nor a time, a distance or a duration.
_END = r"(?!\.?\d|\w|\s*(?:h|min|mins|sec|s|m|cm|km)(?![\w'’])|\s*%|:\d|\s*°|\s*-\s*\d)"
_BEFORE = r"(?<![\w.,:/-])"
_KEYWORD = (
    r"\b(?:articles?|arts?\.|artikels?|artikelen|rules?|règles?|regels?|reglas?|"
    r"regol[ae]|articol[oi]|artículos?)\s+"
)
_SEPARATOR = (
    r"\s*(?:,|;|/|&|\bet\b|\band\b|\ben\b|\bor\b|\bou\b|\bof\b|\by\b|\be\b|\bo\b)\s*"
)
_NUMBERED = re.compile(
    _KEYWORD + rf"({_NUMBER}{_END}(?:{_SEPARATOR}{_NUMBER}{_END})*)", re.IGNORECASE
)
_IN_LIST = re.compile(_NUMBER + _END)
#: Without the word « article »: three levels at least (16.3.2).
_BARE = re.compile(_BEFORE + rf"(\d{{1,3}}(?:\.\d{{1,3}}){{2,5}}){_END}")
_PLAIN = re.compile(rf"^{_NUMBER}$")


def references(text: str, own: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """The article numbers quoted in `text`, once each, in order: after « article »,
    « art. », « artikel », « rule », « règle »… (lists too), or alone with three
    levels at least; `own` (the interpretation's numbers) alone with any."""
    found: list[tuple[int, str]] = []
    for match in _NUMBERED.finditer(text):
        start = match.start(1)
        for item in _IN_LIST.finditer(match.group(1)):
            found.append((start + item.start(), item.group(0)))
    found += [(m.start(1), m.group(1)) for m in _BARE.finditer(text)]
    for number in own:
        if _PLAIN.match(number):
            pattern = _BEFORE + re.escape(number) + _END
            found += [(m.start(), number) for m in re.finditer(pattern, text)]
    out: list[str] = []
    for _position, number in sorted(found):
        if number not in out:
            out.append(number)
    return out


# --- The proposal -------------------------------------------------------------


@dataclass
class Pair:
    """One of its articles and the one with that number in the new edition."""

    number: str
    old: RuleArticle
    new: RuleArticle | None
    changed: bool
    #: Articles of similar meaning, when that number is missing or rewritten.
    suggestions: list[Match] = field(default_factory=list)
    #: The article ticked from the start: the same number, or a close match.
    choice: int | None = None


@dataclass
class Reference:
    """An article number quoted in its title or text, and where it goes now."""

    number: str
    old: RuleArticle | None
    new: RuleArticle | None
    #: Set when `new` is a match by meaning, not the same number.
    similarity: float | None


@dataclass
class Proposal:
    target: RuleVersion
    articles: list[Pair]
    references: list[Reference]


def _with_text(article: RuleArticle, points: Included) -> RuleArticle:
    article.text = whole_text(article, points)
    return article


def _best(matches: list[Match]) -> Match | None:
    best = matches[0] if matches else None
    if best and best.similarity >= settings.CARRY_TICK_SIMILARITY:
        return best
    return None


def proposal(note: Interpretation) -> Proposal:
    """The articles of the active edition with the same numbers, texts to compare
    (`text` set to the whole text, included points with it), articles of similar
    meaning for a number missing or rewritten, and the numbers its text quotes."""
    target = _check(note)
    old_points = included_points(note.version)
    new_points = included_points(target)
    found = {a.number: a for a in target.articles.all()}
    pairs: list[Pair] = []
    for old in note.ordered_articles():
        _with_text(old, old_points)
        new = found.get(old.number)
        if new is not None:
            new = _with_text(reader(new), new_points)
        changed = new is None or (new.title, new.text) != (old.title, old.text)
        pair = Pair(old.number, old, new, changed)
        if new is None or (changed and _rewritten(old, new)):
            pair.suggestions = similar(old, target, {new.pk} if new else set())
            for match in pair.suggestions:
                _with_text(match.article, new_points)
        best = _best(pair.suggestions)
        pair.choice = new.pk if new else (best.article.pk if best else None)
        pairs.append(pair)
    return Proposal(target, pairs, _references(note, target, found))


def _references(
    note: Interpretation, target: RuleVersion, found: dict[str, RuleArticle]
) -> list[Reference]:
    own = {a.number for a in note.articles.all()}
    numbers = references(f"{note.title}\n{note.text}", own)
    olds = {a.number: a for a in note.version.articles.filter(number__in=numbers)}
    out = []
    for number in numbers:
        old = olds.get(number)
        new = found.get(number)
        similarity = None
        if new is None and old is not None:
            best = _best(similar(old, target))
            if best:
                new, similarity = best.article, best.similarity
        out.append(Reference(number, old, new, similarity))
    return out


# --- Carry over, archive, Claude's proposal ------------------------------------


def carry(
    note: Interpretation,
    articles: list[RuleArticle],
    fields: dict[str, Any],
    user: Any = None,
) -> Interpretation:
    """A copy on the active edition, about `articles` (`fields`: its title, text,
    origin, date); the old one points to it (Claude's draft dropped)."""
    with transaction.atomic():
        note = Interpretation.objects.select_for_update().get(pk=note.pk)
        target = _check(note)
        _check_articles(articles, target)
        _drop_proposal(note)
        copy = store_interpretation(Interpretation(**fields), articles)
        note.carried_to = copy
        note.save(update_fields=["carried_to"])
        history.record(copy, InterpretationRevision.CREATE, user)
        history.record(note, InterpretationRevision.CARRY, user)
    index_interpretation(copy)
    return copy


def archive(note: Interpretation, user: Any = None) -> Interpretation:
    """Done with it, without a copy (Claude's draft dropped)."""
    with transaction.atomic():
        note = Interpretation.objects.select_for_update().get(pk=note.pk)
        _check(note)
        _drop_proposal(note)
        note.archived_at = timezone.now()
        note.save(update_fields=["archived_at", "carried_to"])
        history.record(note, InterpretationRevision.ARCHIVE, user)
    return note


SYSTEM = """\
Tu aides l'administrateur d'un assistant sur le règlement du water-polo. Une \
interprétation est un court texte officieux rattaché à des articles d'une édition \
du règlement. Une nouvelle édition est en vigueur : l'interprétation doit être \
reportée sur ses articles, et le texte de certains a changé.

Tu reçois l'interprétation, le texte de ses articles dans l'ancienne édition et \
celui des articles choisis par l'administrateur dans la nouvelle.

- Réécris l'interprétation pour qu'elle reste juste avec les nouveaux textes : \
garde ce qui vaut toujours, corrige ce que le changement contredit (durées, \
sanctions, conditions…), sans rien ajouter que les textes ne disent pas.
- Mets à jour les numéros d'articles cités s'ils ont changé.
- Si un nouveau texte rend l'interprétation sans objet, dis-le en une phrase dans \
`text`.
- `title` : un titre court (moins de 120 caractères) ; `text` : quelques phrases \
claires, dans la langue de l'interprétation, sans titres ni listes à puces.
"""

CACHED_SYSTEM = [
    {"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}
]

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "text": {"type": "string"}},
    "required": ["title", "text"],
    "additionalProperties": False,
}


def _block(articles: list[RuleArticle], points: Included) -> str:
    parts = [
        f"{a.number} {a.title}".strip() + f"\n{whole_text(a, points)}" for a in articles
    ]
    return "\n\n".join(parts) or "(aucun)"


def propose(
    note: Interpretation, articles: list[RuleArticle], user: Any
) -> Interpretation:
    """Claude rewrites it for `articles` of the edition in force: a draft there,
    its copy once validated (`carried_to` meanwhile; an earlier one replaced)."""
    target = _check(note)
    _check_articles(articles, target)
    rules = list({a.pk: a for a in (reader(a) for a in articles)}.values())
    content = "\n\n".join(
        [
            f"Interprétation ({note.version}) :\n{note.title}\n{note.text}",
            "Ses articles dans l'ancienne édition :\n"
            + _block(note.ordered_articles(), included_points(note.version)),
            f"Articles choisis dans la nouvelle édition ({target}) :\n"
            + _block(rules, included_points(target)),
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
    with transaction.atomic():
        note = Interpretation.objects.select_for_update().get(pk=note.pk)
        _check(note)
        _drop_proposal(note)
        draft = store_interpretation(
            Interpretation(
                title=title,
                text=text,
                origin=note.origin,
                date=note.date,
                status=Interpretation.DRAFT,
                author=Interpretation.CLAUDE,
            ),
            rules,
        )
        note.carried_to = draft
        note.save(update_fields=["carried_to"])
        history.record(draft, InterpretationRevision.CREATE, user)
    return draft
