"""The history of an interpretation: one revision per change, append-only."""

from __future__ import annotations

import difflib
import re
from typing import Any

from apps.rules.models import Interpretation, InterpretationRevision

WORDS = re.compile(r"\S+\s*|\s+")


def snapshot(note: Interpretation) -> dict[str, Any]:
    """What a revision keeps of it (also used by the migration's first ones)."""
    return {
        "title": note.title,
        "text": note.text,
        "origin": note.origin,
        "status": note.status,
        "version_label": str(note.version),
        "articles": [
            {"id": a.pk, "number": a.number}
            for a in sorted(note.articles.all(), key=lambda a: (a.position, a.pk))
        ],
    }


def record(note: Interpretation, action: str, user: Any) -> InterpretationRevision:
    """Keep it as it is now, after `action` by `user`."""
    who = user if getattr(user, "pk", None) else None
    return InterpretationRevision.objects.create(
        interpretation=note, action=action, user=who, **snapshot(note)
    )


def diff(before: str, after: str) -> list[dict[str, str]]:
    """The text changed, word by word: equal / insert / delete runs."""
    old, new = WORDS.findall(before), WORDS.findall(after)
    out: list[dict[str, str]] = []

    def add(op: str, words: list[str]) -> None:
        if not words:
            return
        text = "".join(words)
        if out and out[-1]["op"] == op:
            out[-1]["text"] += text
        else:
            out.append({"op": op, "text": text})

    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            add("equal", old[i1:i2])
        else:
            add("delete", old[i1:i2])
            add("insert", new[j1:j2])
    return out


def revisions(note: Interpretation) -> list[tuple[InterpretationRevision, Any]]:
    """Its revisions, the latest first, each with the diff of its text against
    the one before (None for the first)."""
    rows = list(note.revisions.select_related("user"))
    out = []
    for i, row in enumerate(rows):
        previous = rows[i + 1] if i + 1 < len(rows) else None
        out.append((row, diff(previous.text, row.text) if previous else None))
    return out
