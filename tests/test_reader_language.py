# ruff: noqa: F401, F811 (imported fixtures)
"""Searching the rulebook in the reader's language (SEARCH_READER_LANGUAGE, off by
default): the question's language is read from its words."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from apps.chat import answer
from apps.rules.models import RuleSource
from apps.rules.services import activate, import_rules
from apps.search.language import question_language
from apps.search.models import Chunk
from apps.search.search import _by_number, searched_versions
from tests.factories import make_user
from tests.test_answer import ask, claude, conversation, version

BELGIAN_FR = """# 2 LES FAUTES

2.1 Le joueur qui eclabousse est exclu pendant 10 secondes.

FRBN 3.- En Belgique, le joueur qui eclabousse rejoue.
"""

BELGIAN_NL = """# 2 FOUTEN

2.1 De speler die spat wordt 10 seconden uitgesloten.

KBZB 3.- In Belgie speelt de speler die spat opnieuw.
"""


@pytest.fixture
def belgian(version):
    source = RuleSource.objects.create(slug="frbn", name="FRBN", priority=10)
    for language, text in (("fr", BELGIAN_FR), ("nl", BELGIAN_NL)):
        activate(
            import_rules(
                source,
                edition="2030",
                language=language,
                data=text.encode(),
                name=f"{language}.md",
            ).version
        )
    return source


@pytest.mark.parametrize(
    ("question", "language"),
    [
        ("Combien de temps dure un temps mort ?", "fr"),
        ("Que se passe-t-il si le gardien sort de l'eau ?", "fr"),
        ("Hoe lang duurt een periode?", "nl"),
        ("Wat gebeurt er als een speler opzettelijk water spat?", "nl"),
        ("How long is a timeout?", "en"),
        ("What happens when the goalkeeper leaves the water?", "en"),
    ],
)
def test_the_language_of_a_question_is_read(question, language) -> None:
    assert question_language(question) == language


@pytest.mark.parametrize("question", ["", "4.1 ?", "FRBN 16", "article 10.5"])
def test_a_question_without_words_of_a_language_has_none(question) -> None:
    assert question_language(question) is None


def test_every_question_of_the_committed_set_is_read_right() -> None:
    path = Path(__file__).resolve().parent.parent / "eval" / "questions.yaml"
    cases = yaml.safe_load(path.read_text(encoding="utf-8"))
    wrong = [
        (c["question"], c["language"])
        for c in cases
        if question_language(c["question"]) != c["language"]
    ]
    assert wrong == []


def test_off_by_default_the_french_text_is_read(
    belgian, conversation, claude, settings
) -> None:
    assert settings.SEARCH_READER_LANGUAGE is False
    ask(conversation, "Wat zegt artikel 2.1 over de speler die spat?")
    texts = [b["text"] for d in claude.documents for b in d["source"]["content"]]
    assert not any("speler" in t for t in texts)


def test_on_the_reader_s_edition_is_read(
    belgian, conversation, claude, settings
) -> None:
    settings.SEARCH_READER_LANGUAGE = True
    ask(conversation, "Wat zegt artikel 2.1 over de speler die spat?")
    texts = [b["text"] for d in claude.documents for b in d["source"]["content"]]
    assert any("speler die spat" in t for t in texts)
    assert not any("eclabousse" in t for t in texts)
    # The same article in World Aquatics is still read beside it.
    assert any("splashes" in t for t in texts)


def test_the_reader_s_language_comes_from_the_question_then_before_then_the_ui(
    settings, db
) -> None:
    settings.SEARCH_READER_LANGUAGE = True
    dutch = make_user("nl@x.be")
    dutch.ui_language = "nl"
    spanish = make_user("es@x.be")
    spanish.ui_language = "es"
    language = answer.reader_language
    assert language("How long is a timeout?", "", dutch) == "en"
    assert language("4.1 ?", "Hoe lang duurt een periode?", spanish) == "nl"
    assert language("4.1 ?", "", dutch) == "nl"
    # No rulebook in Spanish: the usual order.
    assert language("4.1 ?", "", spanish) is None
    settings.SEARCH_READER_LANGUAGE = False
    assert language("How long is a timeout?", "", dutch) is None


def test_an_answer_is_reused_only_in_the_same_language(belgian) -> None:
    assert answer.reuse_key("q", "nl") != answer.reuse_key("q", None)
    assert answer.reuse_key("q", "fr") == answer.reuse_key("q", None)


def test_a_national_provision_is_found_by_either_name(belgian) -> None:
    for language, number in (("nl", "KBZB 3"), ("fr", "FRBN 3")):
        versions = searched_versions(language)
        for named in ("FRBN 3", "kbzb 3 ?"):
            found = Chunk.objects.filter(pk__in=_by_number(named, versions))
            assert {c.article.number for c in found} == {number}
