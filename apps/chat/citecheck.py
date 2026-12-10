"""The article numbers an answer names that were not among the texts it was given.

Checked by program once the answer is written (nothing is sent to Claude): such an
answer is listed in « Questions à traiter ». Lenient on purpose, a false alarm costs
the superadmin's time: a point of an article read (21.3.1 when 21.3 was read), the
article around one (21 when 21.3 was), a number the texts read refer to (« see
article 4.4.2 ») all count as read."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from apps.chat.passages import Passage

LOGGER = logging.getLogger(__name__)

#: 21.3.1 (never 2026, 10.12.2026 or 2.5,5).
NUMBER = r"\d{1,3}(?:\.\d{1,3}){0,6}(?![\d,]*\d)(?!\.\d)"
#: « 21.3, 21.4 et 22 »: the words between the numbers of a list.
JOIN = (
    r"\s*(?:,|;|/|&|[-–]|\bet\b|\band\b|\ben\b|\be\b|\by\b|\bou\b|\bor\b|\bof\b"
    r"|\bo\b|\bà\b|\ba\b|\bal\b|\bto\b|\btot\b)\s*"
)
MARKER = re.compile(r"\[\d{1,3}\]")
#: « Annexe 3, 1.2 », « Appendix 4 », « bijlage 3, punt 1.2 », « annexe A ».
APPENDIX = re.compile(
    r"(?i:\b(?:annexes?|annex|appendix|appendices|bijlagen?|allegat[oi]|anexos?))"
    r"\s+(?P<name>\d{1,2}\b|[A-Z]\b)"
    r"(?:\s*,\s*(?i:(?:articles?|art\.|artikel|articolo|art[íi]culo|points?|punt"
    r"|punto|rules?|r[èe]gles?|regel|regla|regola|§)\s*)?(?P<point>" + NUMBER + r"))?"
)
#: « FRBN 12 » (a national provision); « FRBN 21.3 » is FRBN's article 21.3.
NATIONAL = re.compile(r"\b(?P<prefix>FRBN|KBZB) (?P<number>" + NUMBER + r")(?![-–/]\d)")
#: Not an article: a measure follows the number (« article 21.3 et 2 minutes »,
#: « rule 5 metres »).
MEASURE = (
    r"(?!\s*(?i:m\b|cm\b|%|m[eè]t|meter|sec|seg|min|jou|play|speler"
    r"|giocator|jugador|fois|times|keer|volt|vec))"
)
#: « article 21.3 », « art. 21.3 », « artikel », « rule », « règle », « regola »...
WORD = re.compile(
    r"(?i:\b(?:articles?|artikel(?:en|s)?|articol[oi]|art[íi]culos?|arts?\.|art\b"
    r"|artt\.|rules?|r[èe]gles?|regels?|reglas?|regol[ae]))"
    r"\s*(?:(?i:n[°o]|nr)\.?\s*)?(?P<list>"
    + NUMBER
    + MEASURE
    + r"(?:"
    + JOIN
    + NUMBER
    + MEASURE
    + r")*)"
)
#: A number alone: 21.3.1, or only numbers in brackets « (21.3 et 21.4) ».
BARE = re.compile(r"(?<![\w.,])\d{1,3}(?:\.\d{1,3}){2,6}(?![\w.,]*\d)(?!\.\d)")
BRACKETS = re.compile(
    r"\((?P<list>\d{1,3}\.\d{1,3}(?:\.\d{1,3})*(?:"
    + JOIN
    + r"\d{1,3}(?:\.\d{1,3})+)*)\s*\)"
)
#: An appendix article's number in the rulebooks (« Annexe 3, 1.2 », « Appendix 4 »).
READ_APPENDIX = re.compile(
    r"^(?i:annexe?|appendix|bijlage)\s+(?P<name>\w{1,3})(?:\s*,\s*(?P<point>.+))?$"
)
READ_NATIONAL = re.compile(r"^(?P<prefix>[A-Z]{2,6}) (?P<number>\d{1,3})$")

Key = tuple[str, tuple[int, ...]]


def _parts(number: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d{1,3}", number))


def _blank(text: str, match: re.Match[str]) -> str:
    """The text with this match taken out (found once only)."""
    return text[: match.start()] + " " * len(match.group()) + text[match.end() :]


def _numbers(found: str) -> list[str]:
    return re.findall(NUMBER, found)


def _cited(text: str) -> list[tuple[int, str, Key]]:
    """(position, label, key) of each number named."""
    out: list[tuple[int, str, Key]] = []
    text = MARKER.sub(lambda m: " " * len(m.group()), text)
    for match in APPENDIX.finditer(text):
        name = match["name"].upper()
        point = match["point"]
        label = f"Annex {name}, {point}" if point else f"Annex {name}"
        out.append((match.start(), label, (f"annex {name}", _parts(point or ""))))
        text = _blank(text, match)
    for match in NATIONAL.finditer(text):
        number = match["number"]
        if "." in number:
            out.append((match.start(), number, ("", _parts(number))))
        else:
            label = f"{match['prefix']} {number}"
            out.append((match.start(), label, ("national", _parts(number))))
        text = _blank(text, match)
    for match in WORD.finditer(text):
        for number in _numbers(match["list"]):
            out.append((match.start(), number, ("", _parts(number))))
        text = _blank(text, match)
    for match in BRACKETS.finditer(text):
        for number in _numbers(match["list"]):
            out.append((match.start(), number, ("", _parts(number))))
        text = _blank(text, match)
    for match in BARE.finditer(text):
        out.append((match.start(), match.group(), ("", _parts(match.group()))))
    return sorted(out, key=lambda found: found[0])


def cited(text: str) -> list[str]:
    """The article numbers `text` names, each once, in order."""
    out: list[str] = []
    for _, label, _ in _cited(text):
        if label not in out:
            out.append(label)
    return out


def _key(number: str) -> Key:
    """An article's number in a rulebook, as compared."""
    number = number.strip()
    if match := READ_APPENDIX.match(number):
        return (f"annex {match['name'].upper()}", _parts(match["point"] or ""))
    if match := READ_NATIONAL.match(number):
        return ("national", _parts(match["number"]))
    return ("", _parts(number))


def _related(a: tuple[int, ...], b: tuple[int, ...]) -> bool:
    """One is the other or a point of it."""
    size = min(len(a), len(b))
    return a[:size] == b[:size]


def _is_read(key: Key, read: set[Key]) -> bool:
    scope, parts = key
    for other_scope, other in read:
        if scope == other_scope and _related(parts, other):
            return True
        # « article 1.2 de l'annexe 3 »: an appendix's point named alone.
        if scope == "" and other_scope.startswith("annex") and other:
            if _related(parts, other):
                return True
        # « FRBN 12 » may be FRBN's article 12.
        if scope == "national" and other_scope == "" and _related(parts, other):
            return True
    return False


def unread(text: str, read: Iterable[str], texts: Iterable[str] = ()) -> list[str]:
    """The numbers `text` names that are not among the articles `read`, nor named
    by the `texts` read."""
    keys = {_key(number) for number in read}
    keys = {k for k in keys if k[1] or k[0]}
    for other in texts:
        keys |= {key for _, _, key in _cited(other)}
    out: list[str] = []
    for _, label, key in _cited(text):
        if label not in out and not _is_read(key, keys):
            out.append(label)
    return out


def check(text: str, read: list[Passage]) -> list[str]:
    """`unread` for an answer written from `read`; never fails (logged): the
    answer must be saved whatever happens here."""
    try:
        numbers: list[str] = []
        texts: list[str] = []
        for passage in read:
            texts.append(passage.context)
            for block in passage.blocks:
                numbers.append(block.article.number)
                texts.append(block.text)
                if block.interpretation:
                    numbers += [a.number for a in block.interpretation.articles.all()]
        return unread(text, numbers, texts)
    except Exception:
        LOGGER.exception("Citation check failed")
        return []
