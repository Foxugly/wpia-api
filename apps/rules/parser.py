"""A rulebook file -> numbered articles, by program (never by an AI): what the site
shows must be the official text.

Article numbers are recognised at the start of a line and checked against the
sequence: a wrapped line starting with « 2.5 metres » or a cross-reference is text,
not an article. Anything doubtful is reported for a human to review (--dry-run).
"""

from __future__ import annotations

import io
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from itertools import pairwise

from pypdf import PdfReader

#: Bounded quantifiers: the files are long, the patterns must stay linear.
HEADING = re.compile(
    r"^(?P<hash>#{1,6} {1,3})?(?:\*\*)?"
    r"(?P<prefix>(?:[A-Z]{2,4}|Art(?:icle|ikel)?\.?|Rule|R[èe]gle|Regel) {1,2})?"
    r"(?P<number>\d{1,3}(?:\.\d{1,3}){0,5})\.?(?:\*\*)?"
    r"(?: {1,8}(?P<rest>\S.{0,2000}))?$"
)
SECTION = re.compile(
    r"^(?:#{1,6} {1,3}\S|(?:PART|SECTION|CHAPTER|CHAPITRE|PARTIE|DEEL|HOOFDSTUK)\b)"
)
#: Headings that hold no article.
CONTENTS = {
    "contents",
    "inhoudsopgave",
    "inhoudstafel",
    "table des matières",
    "table of contents",
}
#: A table-of-contents line (« 2.1 Teams ......... 14 »).
TOC = re.compile(r"\.{4,}[ .]{0,40}\d{1,4}$")
#: An appendix heading (upper case: « see Appendix 4 » is text), possibly numbered.
APPENDIX = re.compile(
    r"^(?:#{1,6} {1,3})?(?:\*\*)?(?:\d{1,3}(?:\.\d{1,3}){0,3}\.? {1,3})?"
    r"(?P<word>APPENDIX|ANNEXE?|BIJLAGE) (?P<number>\d{1,2}|[A-Z])\b"
    r"(?: {0,3}[-–—:.]? {0,3}(?P<title>[^\sa-z].{0,200}))?$"
)
#: A national provision inside the rules (« **FRBN 12.-** In Belgium… »).
NOTE = re.compile(
    r"^(?:\*\*)?(?P<prefix>[A-Z]{2,6}) (?P<number>\d{1,3})\.? ?[-–—](?:\*\*)?"
    r" {0,3}(?P<rest>\S.*)$"
)
STRUCK = re.compile(r"~~(?=\S)[^~]{1,5000}~~")
#: A jump in the numbering larger than this is not believed.
MAX_GAP = 5
#: 2.2.2: the level that is one rule; its points (2.2.2.1...) are part of it.
RULE_DEPTH = 3


class ParseError(Exception):
    """The file cannot be read (message for the user)."""


@dataclass
class ParsedArticle:
    number: str
    key: tuple[int, ...]
    title: str = ""
    section: str = ""
    parent: str | None = None
    lines: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.lines).strip()


@dataclass
class ParsedRules:
    articles: list[ParsedArticle] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: Not imported: shown to the reviewer.
    preamble: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)


def _shape(line: str) -> str:
    """« Page 12 of 80 » and « Page 13 of 80 » are the same running line."""
    return re.sub(r"\d+", "#", line.strip())


def _without_running_lines(pages: list[list[str]]) -> tuple[list[str], list[str]]:
    """Remove the headers and footers: edge lines found on most pages."""
    if len(pages) < 4:
        return [line for page in pages for line in page], []
    seen: Counter[str] = Counter()
    for page in pages:
        seen.update({_shape(x) for x in page[:2] + page[-2:] if x.strip()})
    running = {s for s, n in seen.items() if n > len(pages) / 2}
    kept: list[str] = []
    dropped: list[str] = []
    for page in pages:
        last = len(page) - 2
        for i, line in enumerate(page):
            edge = i < 2 or i >= last
            (dropped if edge and _shape(line) in running else kept).append(line)
    return kept, dropped


def read_lines(data: bytes, name: str) -> tuple[list[str], list[str]]:
    """(lines, removed running headers and footers)."""
    if name.lower().endswith(".pdf"):
        try:
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                raise ParseError("The PDF is encrypted.")
            pages = [
                [
                    x.rstrip()
                    for x in (p.extract_text() or "")
                    .replace("\x00", "")
                    .strip()
                    .splitlines()
                ]
                for p in reader.pages
            ]
        except ParseError:
            raise
        except Exception as exc:  # noqa: BLE001 - pypdf raises many kinds
            raise ParseError("The file is not a readable PDF.") from exc
        if not any(line for page in pages for line in page):
            raise ParseError("The PDF contains no text (a scan?).")
        return _without_running_lines(pages)
    if name.lower().endswith((".md", ".txt")):
        try:
            text = data.decode("utf-8-sig").replace("\x00", "")
            return [x.rstrip() for x in text.splitlines()], []
        except UnicodeDecodeError as exc:
            raise ParseError("The text file is not UTF-8.") from exc
    raise ParseError("Only PDF, Markdown and text files can be imported.")


def _follows(new: tuple[int, ...], last: tuple[int, ...] | None) -> int | None:
    """How many numbers are skipped between `last` and `new`; None = not a successor."""
    if last is None:
        if len(new) == 1:
            return new[0] - 1 if 1 <= new[0] <= MAX_GAP else None
        return 0 if set(new) == {1} else None
    if new <= last:
        return None
    common = 0
    while common < min(len(new), len(last)) and new[common] == last[common]:
        common += 1
    step = new[common] - (last[common] if common < len(last) else 0)
    # Below the level that moved, a new branch starts at 1 (« 3 » then « 3.1.1 »).
    if step < 1 or step > MAX_GAP or any(n != 1 for n in new[common + 1 :]):
        return None
    return step - 1


def _is_title(match: re.Match[str]) -> bool:
    rest = (match["rest"] or "").strip("* ")
    return bool(rest) and len(rest) <= 150 and (bool(match["hash"]) or rest.isupper())


def _article(match: re.Match[str], appendix: str = "") -> ParsedArticle:
    number = match["number"]
    prefix = (match["prefix"] or "").strip()
    rest = (match["rest"] or "").strip()
    title = _is_title(match)
    if rest.count("**") % 2:
        # « **18.3 Red cards:** »: the opening mark went with the number.
        rest = rest.removesuffix("**")
    # « WP 21.3 » is the article's name; « Article 21.3 » is just 21.3.
    name = f"{prefix} {number}" if prefix.isupper() else number
    return ParsedArticle(
        number=f"{appendix}, {name}" if appendix else name,
        key=tuple(int(n) for n in number.split(".")),
        title=rest.strip("* ") if title else "",
        lines=[] if title or not rest else [rest],
    )


def _candidate(line: str) -> re.Match[str] | None:
    """The line may open an article (the numbering then decides)."""
    match = HEADING.match(line)
    # A bare integer is an article only when it looks like a heading: lists and
    # wrapped lines (« 30 seconds each ») start with one too.
    if match and "." not in match["number"] and not match["prefix"]:
        return match if _is_title(match) else None
    return match


def _weight(match: re.Match[str]) -> float:
    """« 3.1 for the fouls » is more likely the end of a sentence than an article."""
    return 0.2 if (match["rest"] or "X").lstrip("*( ")[:1].islower() else 1.0


def _best_sequence(found: list[tuple[int, re.Match[str]]]) -> dict[int, int]:
    """{line: numbers skipped before it} for the most plausible run of articles.

    Chosen over the whole document: taken one line at a time, a single
    cross-reference at the start of a line would swallow every article up to the
    one it names. On a tie the later lines win (the body, not a table of contents).
    """
    keys = [tuple(int(n) for n in m["number"].split(".")) for _, m in found]
    best: list[tuple[float, int | None, int] | None] = []
    for i, (_, match) in enumerate(found):
        options: list[tuple[float, int, int | None, int]] = []
        if (skipped := _follows(keys[i], None)) is not None:
            options.append((-0.3 * skipped, -1, None, skipped))
        for j in range(i):
            previous = best[j]
            if previous and (skipped := _follows(keys[i], keys[j])) is not None:
                options.append((previous[0] - 0.3 * skipped, j, j, skipped))
        if options:
            score, _, origin, skipped = max(options, key=lambda o: o[:2])
            best.append((score + _weight(match), origin, skipped))
        else:
            best.append(None)
    ends = [(b[0], i) for i, b in enumerate(best) if b]
    chosen: dict[int, int] = {}
    cursor = max(ends)[1] if ends else None
    while cursor is not None:
        entry = best[cursor]
        assert entry is not None
        chosen[found[cursor][0]] = entry[2]
        cursor = entry[1]
    return chosen


def _appendices(lines: list[str]) -> dict[int, re.Match[str]]:
    """Where each appendix starts: its last heading (a first one is the contents)."""
    last: dict[str, tuple[int, re.Match[str]]] = {}
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not TOC.search(stripped) and (match := APPENDIX.match(stripped)):
            last[match["number"]] = (i, match)
    return dict(last.values())


def _number(
    found: list[tuple[int, re.Match[str]]], starts: list[int]
) -> dict[int, int]:
    """`_best_sequence` of each part: the numbering restarts in an appendix."""
    chosen: dict[int, int] = {}
    edges = [-1, *starts, sys.maxsize]
    for start, end in pairwise(edges):
        chosen |= _best_sequence([f for f in found if start < f[0] < end])
    return chosen


def parse_lines(lines: list[str]) -> ParsedRules:
    out = ParsedRules()
    # Struck text (« ~~not applied here~~ ») counts for the numbering only.
    plain = [line.replace("~~", "") for line in lines]
    kept = [STRUCK.sub("", line) for line in lines]
    appendices = _appendices(kept)
    found = [
        (i, match)
        for i, line in enumerate(plain)
        if i not in appendices
        and not TOC.search(line.strip())
        and (match := _candidate(line.strip()))
    ]
    matches, chosen = dict(found), _number(found, sorted(appendices))
    current: ParsedArticle | None = None
    appendix: ParsedArticle | None = None
    names: dict[tuple[int, ...], str] = {}
    notes: dict[str, int] = {}
    section = ""

    def add(article: ParsedArticle, skipped: int = 0) -> ParsedArticle:
        if skipped:
            out.warnings.append(
                f"Numbering gap: {skipped} missing before {article.number}"
            )
        article.section = section
        out.articles.append(article)
        return article

    for i, line in enumerate(kept):
        stripped = line.strip()
        if line != lines[i]:
            out.dropped.append(lines[i])
        if "~~" in line:
            out.warnings.append(f"Unclosed ~~: « {stripped[:80]} »")
        if match := appendices.get(i):
            section = stripped.lstrip("#").strip("* ")
            section = section[section.index(match["word"]) :]
            appendix = current = add(
                ParsedArticle(
                    number=f"{match['word'].capitalize()} {match['number']}",
                    key=(),
                    title=(match["title"] or "").strip("* "),
                )
            )
            names = {}
        elif i in chosen:
            match = matches[i]
            key = tuple(int(n) for n in match["number"].split("."))
            if line != lines[i]:
                # The number may be struck, or only words after it.
                match = _candidate(stripped)
                if match is None or not (match["rest"] or "").strip("* "):
                    current = None  # its text is struck too: see below
                    continue
            name = appendix.number if appendix else ""
            current = add(_article(match, name), chosen[i])
            for size in range(len(key) - 1, 0, -1):
                if parent := names.get(key[:size]):
                    current.parent = parent
                    break
            else:
                current.parent = appendix.number if appendix else None
            names[key] = current.number
        elif (note := NOTE.match(stripped)) and 1 <= int(note["number"]) - notes.get(
            note["prefix"], 0
        ) <= MAX_GAP:
            n = int(note["number"])
            chapter = max((k for k in names if len(k) == 1), default=None)
            current = add(
                ParsedArticle(
                    number=f"{note['prefix']} {n}",
                    key=(),
                    parent=names[chapter]
                    if chapter
                    else (appendix.number if appendix else None),
                    lines=[note["rest"]],
                ),
                n - notes.get(note["prefix"], 0) - 1,
            )
            notes[note["prefix"]] = n
        elif TOC.search(stripped):
            out.dropped.append(line)
        elif SECTION.match(stripped) and len(stripped) <= 200 and i not in matches:
            heading = stripped.lstrip("#").strip("* ")
            if heading.lower() not in CONTENTS:
                section = heading
            if current is None:
                out.preamble.append(line)
        else:
            if i in matches and stripped:
                out.warnings.append(f"Not taken as an article: « {stripped[:80]} »")
            if current:
                current.lines.append(line)
            elif not out.articles:
                out.preamble.append(line)
            elif stripped.strip("#* "):
                out.dropped.append(line)
                out.warnings.append(f"Text after a struck article: « {stripped[:80]} »")
    for article in out.articles:
        if not article.text and not article.title:
            out.warnings.append(f"Article {article.number} is empty")
    return out


def _fold(parsed: ParsedRules, depth: int = RULE_DEPTH) -> None:
    """Points below `depth` (2.2.2.1…) are read and cited with their rule (2.2.2):
    alone, « twelve field players; » means nothing."""
    by_number = {a.number: a for a in parsed.articles}
    kept: list[ParsedArticle] = []
    for article in parsed.articles:
        rule = article
        while len(rule.key) > depth and rule.parent in by_number:
            rule = by_number[rule.parent]
        if rule is article or len(rule.key) != depth:
            kept.append(article)
            continue
        while rule.lines and not rule.lines[-1].strip():
            rule.lines.pop()
        number = article.number.rsplit(", ", 1)[-1]
        head = f"{number} {article.title}".strip()
        if article.title or not article.lines:
            rule.lines += [head, *article.lines]
        else:
            rule.lines += [f"{head} {article.lines[0]}", *article.lines[1:]]
    parsed.articles = kept


def parse_rules(data: bytes, name: str) -> ParsedRules:
    lines, running = read_lines(data, name)
    out = parse_lines(lines)
    _fold(out)
    out.dropped = running + out.dropped
    if not out.articles:
        raise ParseError("No numbered article was found.")
    return out


def split_text(text: str, limit: int = 2500) -> list[str]:
    """Cut a long article between two lines (never inside one)."""
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.split("\n"):
        if current and size + len(line) > limit:
            pieces.append("\n".join(current).strip())
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    pieces.append("\n".join(current).strip())
    return [p for p in pieces if p] or [""]
