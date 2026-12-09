"""Cutting a rulebook by article (no database)."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from apps.rules.parser import ParseError, parse_lines, parse_rules, split_text

EXTRACT = Path(__file__).parent / "fixtures" / "extrait-fictif.md"


def pdf(pages: list[list[str]]) -> bytes:
    writer = PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(width=595, height=842)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        fonts = DictionaryObject({NameObject("/F1"): writer._add_object(font)})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
        ops = ["BT /F1 11 Tf 50 800 Td 14 TL"]
        for line in lines:
            ops.append(f"({line}) Tj T*")
        stream = DecodedStreamObject()
        stream.set_data("\n".join([*ops, "ET"]).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.fixture
def extract():
    return parse_rules(EXTRACT.read_bytes(), EXTRACT.name)


def numbers(parsed) -> list[str]:
    return [a.number for a in parsed.articles]


def test_every_article_of_the_extract_in_order(extract) -> None:
    expected = "1 1.1 1.2 2 2.1 2.1.1 2.2 3 3.1 3.3 4 4.1 4.2"
    assert numbers(extract) == expected.split()


def test_text_is_exact_and_wrapped_lines_stay_in_their_article(extract) -> None:
    by = {a.number: a for a in extract.articles}
    assert by["2.2"].text == (
        "A team may request 1 timeout per period, of\n30 seconds each."
    )
    assert by["3.1"].text.endswith("\n2.5 metres of the goal.")
    assert by["1.2"].text.endswith("\n3.1 for the fouls near the goal.")
    assert by["2.1"].text == (
        "Each team has 6 players in the water:\n\n(a) one goalkeeper;\n\n"
        "(b) five field players."
    )


def test_titles_parents_and_sections(extract) -> None:
    by = {a.number: a for a in extract.articles}
    assert (by["4"].title, by["4"].text) == ("EXCLUSION FOULS", "")
    assert (by["2.1.1"].parent, by["2.1"].parent, by["2"].parent) == ("2.1", "2", None)
    assert by["1.1"].section == "PART ONE - THE GAME"
    assert by["4.2"].section == "PART TWO - THE FOULS"


def test_doubts_are_reported_for_review(extract) -> None:
    text = "\n".join(extract.warnings)
    assert "1 missing before 3.3" in text
    assert "3.1 for the fouls" in text and "2.5 metres" in text
    assert any("not the rules" in line for line in extract.preamble)


def test_no_line_of_the_source_is_lost(extract) -> None:
    kept = "\n".join(
        [*extract.preamble, *extract.dropped]
        + [f"{a.section}\n{a.number} {a.title}\n{a.text}" for a in extract.articles]
    )
    for line in EXTRACT.read_text(encoding="utf-8").splitlines():
        missing = [w for w in line.strip("# ").split() if w not in kept]
        assert not missing, (line, missing)


@pytest.mark.parametrize(
    ("line", "number"),
    [
        ("WP 1 THE FIELD", "WP 1"),
        ("Article 1 THE FIELD", "1"),
        ("Art. 1.1 Text of the article.", "1.1"),
        ("**1.1** Text of the article.", "1.1"),
        ("1.1. Text of the article.", "1.1"),
    ],
)
def test_ways_to_print_a_number(line, number) -> None:
    assert numbers(parse_lines([line, "more"])) == [number]


def test_repeated_number_is_not_a_second_article() -> None:
    parsed = parse_lines(["1.1 First.", "1.2 Second.", "1.1 again"])
    assert numbers(parsed) == ["1.1", "1.2"] and len(parsed.warnings) == 1
    assert parsed.articles[-1].text == "Second.\n1.1 again"


def test_table_of_contents_is_skipped() -> None:
    parsed = parse_lines(
        ["1.1 The field ......... 3", "1.2 Teams ........ 4", "1.1 A."]
    )
    assert numbers(parsed) == ["1.1"] and len(parsed.dropped) == 2


def test_table_of_contents_without_dots_gives_way_to_the_body() -> None:
    contents = ["1 THE FIELD", "1.1 Size", "1.2 Goal", "2 TEAMS", "2.1 Players"]
    body = ["1 THE FIELD", "1.1 Wide.", "1.2 Blue.", "2 TEAMS", "2.1 Six."]
    parsed = parse_lines(contents + body)
    assert [a.text or a.title for a in parsed.articles] == [
        "THE FIELD", "Wide.", "Blue.", "TEAMS", "Six.",
    ]  # fmt: skip


def test_a_cross_reference_never_swallows_the_articles_before_it() -> None:
    lines = [f"{a}.{b} Rule text, see" for a in range(1, 8) for b in range(1, 6)]
    lines.insert(2, "5.4 See above.")
    parsed = parse_lines(lines)
    assert len(parsed.articles) == 35
    assert parsed.warnings == ["Not taken as an article: « 5.4 See above. »"]


def test_a_large_document_stays_fast() -> None:
    import time

    lines = [
        f"{a}.{b}.{c} Rule text."
        for a in range(1, 16) for b in range(1, 11) for c in range(1, 11)
    ]  # fmt: skip
    start = time.monotonic()
    assert len(parse_lines(lines).articles) == 1500
    assert time.monotonic() - start < 20


def test_pdf_pages_are_joined_without_headers_and_footers() -> None:
    body = [["1.1 The field", "is wide."], ["1.2 The goal"], ["is blue."], ["1.3 End."]]
    pages = [["RULES 2030", *b, f"Page {i} of 4"] for i, b in enumerate(body, 1)]
    parsed = parse_rules(pdf(pages), "rules.pdf")
    assert [(a.number, a.text) for a in parsed.articles] == [
        ("1.1", "The field\nis wide."),
        ("1.2", "The goal\nis blue."),
        ("1.3", "End."),
    ]
    assert len(parsed.dropped) == 8


@pytest.mark.parametrize(
    ("data", "name"),
    [
        (b"not a pdf", "x.pdf"),
        (pdf([[]]), "scan.pdf"),
        (b"\xff\xfe\x00", "x.txt"),
        (b"no article here", "x.md"),
        (b"1.1 x", "x.docx"),
    ],
)
def test_unusable_files_are_refused(data, name) -> None:
    with pytest.raises(ParseError):
        parse_rules(data, name)


def test_long_text_is_cut_between_lines_and_loses_nothing() -> None:
    lines = [f"{i} " + "x" * 90 for i in range(100)]
    pieces = split_text("\n".join(lines), 1000)
    assert len(pieces) > 5 and all(len(p) <= 1100 for p in pieces)
    assert "\n".join(pieces).split("\n") == lines
    assert split_text("short") == ["short"]


APPENDICES = [
    "# 1 THE FIELD", "1.1 Wide.", "# 2 APPENDICES",
    "## 2.1. APPENDIX 1 – DIAGRAM", "A drawing.",
    "## 2.9 APPENDIX 9: SMALL GAME", "### 2 TEAMS", "2.1 Four players.",
    "### 3 FOULS", "3.1 See APPENDIX 1 for fouls.",
]  # fmt: skip


def test_an_appendix_has_its_own_numbering() -> None:
    parsed = parse_lines(APPENDICES)
    assert numbers(parsed) == [
        "1", "1.1", "2", "Appendix 1", "Appendix 9", "Appendix 9, 2",
        "Appendix 9, 2.1", "Appendix 9, 3", "Appendix 9, 3.1",
    ]  # fmt: skip
    by = {a.number: a for a in parsed.articles}
    assert (by["Appendix 1"].title, by["Appendix 1"].text) == ("DIAGRAM", "A drawing.")
    assert by["Appendix 9, 2.1"].parent == "Appendix 9, 2"
    assert by["Appendix 9, 2"].parent == "Appendix 9"
    assert by["Appendix 9, 2.1"].section == "APPENDIX 9: SMALL GAME"
    assert "missing before Appendix 9, 2" in parsed.warnings[0]


def test_an_appendix_listed_in_the_contents_starts_in_the_body() -> None:
    parsed = parse_lines(
        ["APPENDIX 1 DIAGRAM", "1 THE FIELD", "1.1 Wide.", "APPENDIX 1 DIAGRAM", "A."]
    )
    assert numbers(parsed) == ["1", "1.1", "Appendix 1"]


def test_national_provisions_are_articles_of_their_chapter() -> None:
    parsed = parse_lines(
        ["# 1 THE FIELD", "1.1 Wide.", "**FRBN 1.-** Narrow here.", "Really.",
         "# 2 TEAMS", "2.1 Six.", "FRBN 2.– Five here.", "2.2 Caps."]
    )  # fmt: skip
    assert numbers(parsed) == ["1", "1.1", "FRBN 1", "2", "2.1", "FRBN 2", "2.2"]
    by = {a.number: a for a in parsed.articles}
    assert by["FRBN 1"].text == "Narrow here.\nReally."
    assert (by["FRBN 1"].parent, by["FRBN 2"].parent) == ("1", "2")
    assert (by["1.1"].text, by["2.2"].parent) == ("Wide.", "2")


def test_struck_text_is_not_a_rule() -> None:
    parsed = parse_lines(
        ["# 1 THE FIELD", "1.1 Wide ~~and long~~.", "~~**1.2.** Deep.~~",
         "~~1.2.1 Very.~~", "1.2.2 Blue.", "**1.3.** ~~Warm.~~", "### ~~1.4 Cold~~",
         "1.5 End."]
    )  # fmt: skip
    assert [(a.number, a.parent) for a in parsed.articles] == [
        ("1", None), ("1.1", "1"), ("1.2.2", "1"), ("1.5", "1"),
    ]  # fmt: skip
    assert parsed.articles[1].text == "Wide ."
    assert parsed.articles[2].text == "Blue."
    assert not parsed.warnings
    assert any("Deep." in x for x in parsed.dropped)
    assert any("and long" in x for x in parsed.dropped)


def test_an_unclosed_strike_is_reported() -> None:
    parsed = parse_lines(["1.1 Wide ~~and long."])
    assert "~~" in parsed.warnings[0] and "and long" in parsed.articles[0].text


def test_bold_that_spans_the_number_leaves_no_mark() -> None:
    parsed = parse_lines(["1.1 A.", "**1.2 Red cards:**"])
    assert parsed.articles[1].text == "Red cards:"


@pytest.mark.parametrize(
    "heading", ["Table des matières", "Inhoudsopgave", "CONTENTS", "Table of contents"]
)
def test_the_table_of_contents_is_not_a_section(heading) -> None:
    text = f"## {heading}\n\n# 1 THE FIELD\n\n1.1 It is wet.\n"
    parsed = parse_rules(text.encode(), "rules.md")
    assert [a.section for a in parsed.articles] == ["", ""]


FOLDED = """\
## 2 TEAMS
2.2 Start list
2.2.2 Each start list must include:
2.2.2.1 twelve field players;
2.2.2.2 one goalkeeper,
with a cap.
2.2.2.2.1 A red cap.
2.2.3 Other rule.
"""


def test_below_the_third_level_points_are_included_in_their_rule() -> None:
    parsed = parse_rules(FOLDED.encode(), "rules.md")
    assert numbers(parsed) == [
        "2", "2.2", "2.2.2", "2.2.2.1", "2.2.2.2", "2.2.2.2.1", "2.2.3"
    ]  # fmt: skip
    included = {a.number for a in parsed.articles if a.included}
    assert included == {"2.2.2.1", "2.2.2.2", "2.2.2.2.1"}
    by = {a.number: a for a in parsed.articles}
    assert by["2.2.2"].text == "Each start list must include:"
    assert by["2.2.2.2"].text == "one goalkeeper,\nwith a cap."
