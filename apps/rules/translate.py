"""Interpretations across languages.

The versions of one source and edition in other languages share their article
numbers. Claude proposes the translation of a validated interpretation on each
of them (`propose`): a draft in its group (`Interpretation.group`), about the
same numbers there, that the superadmin validates. Never across sources: the
FRBN and World Aquatics are different rulebooks.

A validated translation whose source then changes is « to review »
(`translation_stale`, `mark_stale`); proposed again, its new draft replaces its
text once validated (`merge`), so it keeps its id and its history."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from django.db import transaction
from django.db.models import QuerySet

from apps.ai.client import structured
from apps.api.errors import ServiceError
from apps.rules import history
from apps.rules.models import (
    Interpretation,
    InterpretationRevision,
    RuleArticle,
    RuleVersion,
)
from apps.rules.services import store_interpretation
from apps.rules.tree import Included, included_points, reader, whole_text

KIND = "translate"
TITLE_MAX = 200
LANGUAGE_NAMES = {"fr": "français", "en": "anglais", "nl": "néerlandais"}

SYSTEM = """\
Tu aides l'administrateur d'un assistant sur le règlement du water-polo. Une \
interprétation est un court texte officieux rattaché à des articles d'un \
règlement. Le même règlement existe dans une autre langue, avec les mêmes \
numéros d'articles : tu traduis l'interprétation dans cette langue.

Tu reçois l'interprétation, le texte de ses articles dans sa langue, et le texte \
des articles de mêmes numéros dans la langue cible.

- Garde exactement le sens : n'ajoute, ne retire ni n'adoucis rien (durées, \
sanctions, conditions, exceptions).
- Nomme les termes du règlement comme le texte des articles dans la langue cible \
les nomme (le nom d'une faute, d'une sanction, d'un officiel), pas par une \
traduction libre.
- Garde les numéros d'articles tels quels.
- `title` : un titre court (moins de 120 caractères) ; `text` : le texte traduit, \
sans titres ni listes à puces, entièrement dans la langue cible.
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


@dataclass
class Translation:
    """What was proposed for one version."""

    version: RuleVersion
    #: The draft; none when no article of its numbers exists there.
    interpretation: Interpretation | None
    #: Its article numbers that this version does not have.
    missing: list[str] = field(default_factory=list)


def targets(note: Interpretation) -> QuerySet[RuleVersion]:
    """The active versions of its source and edition in another language."""
    return (
        RuleVersion.objects.filter(
            active=True, source=note.version.source_id, edition=note.version.edition
        )
        .exclude(language=note.version.language)
        .select_related("source")
        .order_by("language")
    )


def group_of(note: Interpretation) -> QuerySet[Interpretation]:
    """Its group, itself included (itself alone if it has none)."""
    if note.group is None:
        return Interpretation.objects.filter(pk=note.pk)
    return Interpretation.objects.filter(group=note.group)


def _done(note: Interpretation, version: RuleVersion) -> bool:
    """Its group already has a validated translation there, up to date."""
    return (
        note.group is not None
        and group_of(note)
        .filter(
            version=version,
            status=Interpretation.VALIDATED,
            translation_stale=False,
        )
        .exists()
    )


def _block(articles: list[RuleArticle], points: Included) -> str:
    parts = [
        f"{a.number} {a.title}".strip() + f"\n{whole_text(a, points)}" for a in articles
    ]
    return "\n\n".join(parts) or "(aucun)"


def _ask(
    note: Interpretation, version: RuleVersion, articles: list[RuleArticle], user: Any
) -> tuple[str, str]:
    language = LANGUAGE_NAMES.get(version.language, version.language)
    content = "\n\n".join(
        [
            f"Langue cible : {language}",
            f"Interprétation ({note.version}) :\n{note.title}\n{note.text}",
            "Ses articles :\n"
            + _block(note.ordered_articles(), included_points(note.version)),
            f"Les mêmes articles dans la langue cible ({version}) :\n"
            + _block(articles, included_points(version)),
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
    return title, text


def propose(
    note: Interpretation, user: Any, versions: list[int] | None = None
) -> list[Translation]:
    """Claude's translation on each other language of its source and edition
    (`versions`: only those), as drafts of its group; a language already
    validated and up to date is skipped, an earlier draft there replaced."""
    if note.status != Interpretation.VALIDATED:
        raise ServiceError(
            "interpretation_not_validated",
            "Only a validated interpretation is translated.",
            409,
        )
    numbers = [a.number for a in note.ordered_articles()]
    out = []
    for version in targets(note):
        if (versions is not None and version.pk not in versions) or _done(
            note, version
        ):
            continue
        found = {a.number: a for a in version.articles.filter(number__in=numbers)}
        articles = [reader(found[n]) for n in numbers if n in found]
        missing = [n for n in numbers if n not in found]
        if not articles:
            out.append(Translation(version, None, missing))
            continue
        title, text = _ask(note, version, articles, user)
        with transaction.atomic():
            source = Interpretation.objects.select_for_update().get(pk=note.pk)
            if source.group is None:
                source.group = uuid.uuid4()
                source.save(update_fields=["group"])
            note.group = source.group
            group_of(source).filter(
                version=version, status=Interpretation.DRAFT
            ).delete()
            draft = store_interpretation(
                Interpretation(
                    title=title,
                    text=text,
                    origin=note.origin,
                    date=note.date,
                    status=Interpretation.DRAFT,
                    author=Interpretation.CLAUDE,
                    group=source.group,
                    translated_from=source,
                ),
                articles,
            )
            history.record(draft, InterpretationRevision.TRANSLATE, user)
        out.append(Translation(version, draft, missing))
    return out


def merge(note: Interpretation, user: Any) -> Interpretation:
    """A translation just validated (in the caller's transaction): if its group
    has a validated one on its version already (to review), that one takes its
    title, text and articles and it is deleted. Returns the one that stays."""
    if note.translated_from_id is None or note.group is None:
        return note
    old = (
        Interpretation.objects.select_for_update()
        .filter(
            group=note.group, version=note.version_id, status=Interpretation.VALIDATED
        )
        .exclude(pk=note.pk)
        .first()
    )
    if old is None:
        return note
    old.title, old.text, old.origin, old.date = (
        note.title,
        note.text,
        note.origin,
        note.date,
    )
    old.translated_from_id = note.translated_from_id
    old.translation_stale = False
    old.save()
    old.articles.set(list(note.articles.all()))
    history.record(old, InterpretationRevision.TRANSLATE, user)
    note.delete()
    return old


def meaning(note: Interpretation) -> tuple[str, str, list[int]]:
    """What a translation depends on."""
    return note.title, note.text, sorted(a.pk for a in note.articles.all())


def mark_stale(note: Interpretation, before: tuple[str, str, list[int]]) -> None:
    """After an edit: if its meaning changed, the validated translations made
    from it are to review; itself, if it was one to review, is reviewed."""
    if meaning(note) == before:
        return
    note.translations.filter(status=Interpretation.VALIDATED).update(
        translation_stale=True
    )
    if note.translation_stale:
        note.translation_stale = False
        note.save(update_fields=["translation_stale"])
