"""Interpretations of a replaced edition: carried over by hand, or archived.

An interpretation is « to carry » while its version is inactive and another
version of the same source and language is active, until it is carried over (a
copy on the active version, `carried_to`) or archived. Never automatic: the rule
may have changed. The old one stays on its version, as history."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.utils import timezone

from apps.api.errors import ServiceError
from apps.rules.models import Interpretation, RuleArticle, RuleVersion
from apps.rules.services import index_interpretation, store_interpretation
from apps.rules.tree import included_points, reader, whole_text

CURRENT = "current"
TO_CARRY = "to_carry"
CARRIED = "carried"
ARCHIVED = "archived"
STATES = [CURRENT, TO_CARRY, CARRIED, ARCHIVED]


def with_replaced(notes: QuerySet[Interpretation]) -> QuerySet[Interpretation]:
    """`replaced`: its version is inactive, another of its rulebook is active."""
    active = RuleVersion.objects.filter(
        active=True,
        source=OuterRef("version__source"),
        language=OuterRef("version__language"),
    )
    return notes.annotate(replaced=Exists(active))


def to_carry(notes: QuerySet[Interpretation]) -> QuerySet[Interpretation]:
    return with_replaced(notes).filter(
        status=Interpretation.VALIDATED,
        replaced=True,
        version__active=False,
        carried_to__isnull=True,
        archived_at__isnull=True,
    )


def state(note: Interpretation) -> str:
    if note.carried_to_id:
        return CARRIED
    if note.archived_at:
        return ARCHIVED
    replaced = getattr(note, "replaced", None)
    if replaced is None:
        replaced = to_carry(Interpretation.objects.filter(pk=note.pk)).exists()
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


@dataclass
class Pair:
    """One of its articles and the one with that number in the new edition."""

    number: str
    old: RuleArticle
    new: RuleArticle | None
    changed: bool


@dataclass
class Proposal:
    target: RuleVersion
    articles: list[Pair]


def proposal(note: Interpretation) -> Proposal:
    """The articles of the active edition with the same numbers, texts to compare
    (`text` set to the whole text, included points with it)."""
    target = _check(note)
    old_points = included_points(note.version)
    new_points = included_points(target)
    found = {a.number: a for a in target.articles.all()}
    pairs: list[Pair] = []
    for old in note.ordered_articles():
        old.text = whole_text(old, old_points)
        new = found.get(old.number)
        if new is not None:
            new = reader(new)
            new.text = whole_text(new, new_points)
        changed = new is None or (new.title, new.text) != (old.title, old.text)
        pairs.append(Pair(old.number, old, new, changed))
    return Proposal(target, pairs)


def carry(
    note: Interpretation, articles: list[RuleArticle], fields: dict[str, Any]
) -> Interpretation:
    """A copy on the active edition, about `articles` (`fields`: its title, text,
    origin, date); the old one points to it."""
    with transaction.atomic():
        note = Interpretation.objects.select_for_update().get(pk=note.pk)
        target = _check(note)
        if any(reader(a).version_id != target.pk for a in articles):
            raise ServiceError(
                "carry_wrong_version",
                "Carry an interpretation over to the edition in force only.",
            )
        copy = store_interpretation(Interpretation(**fields), articles)
        note.carried_to = copy
        note.save(update_fields=["carried_to"])
    index_interpretation(copy)
    return copy


def archive(note: Interpretation) -> Interpretation:
    """Done with it, without a copy."""
    with transaction.atomic():
        note = Interpretation.objects.select_for_update().get(pk=note.pk)
        _check(note)
        note.archived_at = timezone.now()
        note.save(update_fields=["archived_at"])
    return note
