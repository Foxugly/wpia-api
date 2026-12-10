"""Answers that name an article they were not given (apps.chat.citecheck)."""

from __future__ import annotations

import logging

import pytest

from apps.chat import answer, citecheck
from apps.chat.citecheck import cited, unread
from apps.chat.models import Message
from tests import test_answer
from tests.factories import make_note
from tests.test_answer import answered, ask, cite, other_conversation

# The fixtures of the answers' tests.
claude = test_answer.claude
conversation = test_answer.conversation
version = test_answer.version

# Extraction, in the five languages.


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("Selon l'article 21.3, il est exclu.", ["21.3"]),
        ("Voir l'art. 22.1 et l'art 4.", ["22.1", "4"]),
        ("Les articles 21.3, 21.4 et 22 le disent.", ["21.3", "21.4", "22"]),
        ("La règle 5.6 s'applique.", ["5.6"]),
        (
            "Volgens artikel 21.3 en artikels 4.2 en 4.3 is dat zo.",
            ["21.3", "4.2", "4.3"],
        ),
        ("Under rule 21.3 (see also Article 5), he is excluded.", ["21.3", "5"]),
        ("Rules 7.1 and 7.2 apply.", ["7.1", "7.2"]),
        ("Secondo l'articolo 21.3 e la regola 9, sì.", ["21.3", "9"]),
        ("Según el artículo 21.3 y la regla 22.1, sí.", ["21.3", "22.1"]),
        ("L'article n° 12.2 le prévoit.", ["12.2"]),
        ("**Article 21.3** : exclusion.", ["21.3"]),
        ("Il est exclu (article 21.3)[1][2].", ["21.3"]),
        ("Articles 21.3 à 21.5.", ["21.3", "21.5"]),
        ("Article 21.3 et 2 minutes d'exclusion.", ["21.3"]),
        ("Rule 5 metres from the goal.", []),
    ],
)
def test_article_numbers_are_found(text, numbers) -> None:
    assert cited(text) == numbers


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("Voir l'Annexe 3, 1.2.", ["Annex 3, 1.2"]),
        ("See Appendix 4.", ["Annex 4"]),
        ("Zie bijlage 3, punt 1.2.", ["Annex 3, 1.2"]),
        ("Vedi l'allegato 2.", ["Annex 2"]),
        ("Véase el anexo 2, artículo 1.", ["Annex 2, 1"]),
        ("L'annexe A le montre.", ["Annex A"]),
        # « a » is a verb, not an appendix letter.
        ("L'annexe a été revue.", []),
    ],
)
def test_appendices_are_found(text, numbers) -> None:
    assert cited(text) == numbers


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("La disposition FRBN 12 le prévoit.", ["FRBN 12"]),
        ("KBZB 3 zegt het.", ["KBZB 3"]),
        # The edition, not a provision.
        ("Selon le règlement FRBN 2026-2027, oui.", []),
        # FRBN's own article 21.3.
        ("En Belgique (FRBN 21.3), non.", ["21.3"]),
    ],
)
def test_national_provisions_are_found(text, numbers) -> None:
    assert cited(text) == numbers


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("Il est exclu (21.3).", ["21.3"]),
        ("Il est exclu (21.3 et 21.4).", ["21.3", "21.4"]),
        ("Le point 21.3.1 précise le cas.", ["21.3.1"]),
        # Measures, durations and dates are not articles.
        ("La ligne des 2 m, à 2.5 m du but, pendant 20 secondes.", []),
        ("(2.5 m)", []),
        ("Le 10.12.2026, à 20.00.", []),
        ("Nothing is cited here, as a rule of thumb.", []),
    ],
)
def test_bare_numbers(text, numbers) -> None:
    assert cited(text) == numbers


def test_each_number_once_in_order() -> None:
    assert cited("Article 22, puis article 21.3, puis article 22.") == ["22", "21.3"]


# What counts as read.


@pytest.mark.parametrize(
    ("text", "read", "missing"),
    [
        ("article 21.3", ["21.3"], []),
        ("article 21.3", ["21.4"], ["21.3"]),
        # A point of an article read, or the article around one.
        ("article 21.3.1", ["21.3"], []),
        ("article 21", ["21.3"], []),
        ("article 2", ["21.3"], ["2"]),
        ("article 21.31", ["21.3"], ["21.31"]),
        # Appendices: by their number, whatever the language of the rulebook.
        ("Annexe 3, 1.2", ["Appendix 3, 1.2"], []),
        ("Annexe 3", ["Annexe 3, 1.2"], []),
        ("Annexe 3, 1.2.1", ["Bijlage 3, 1.2"], []),
        ("Annexe 4", ["Annexe 3, 1.2"], ["Annex 4"]),
        ("Annexe 3, 2.1", ["Annexe 3, 1.2"], ["Annex 3, 2.1"]),
        # « article 1.2 de l'annexe 3 ».
        ("article 1.2 de l'annexe 3", ["Annexe 3, 1.2"], []),
        # National provisions: FRBN and KBZB are the same ones.
        ("FRBN 12", ["KBZB 12"], []),
        ("FRBN 12", ["FRBN 13"], ["FRBN 12"]),
        ("FRBN 12", ["12.4"], []),
    ],
)
def test_what_was_read(text, read, missing) -> None:
    assert unread(text, read) == missing


def test_a_number_the_texts_read_refer_to_counts_as_read() -> None:
    texts = ["Conformément à l'article 4.4.2, le tir est rejoué."]
    assert unread("article 4.4.2", ["21.3"], texts) == []


# In the answers.


def _ask_citing(conversation, claude, text: str) -> Message:
    claude.script = [(text, [cite(0, 1)])]
    ask(conversation)
    return answered(conversation)


def test_an_answer_citing_what_it_read_is_not_flagged(version, conversation, claude):
    # « splashes » reads article 2.1 (and its siblings in 2).
    message = _ask_citing(conversation, claude, "Exclu selon l'article 2.1.")
    assert message.unread_citations == []


def test_an_answer_citing_an_article_it_did_not_read_is_flagged(
    version, conversation, claude
):
    message = _ask_citing(conversation, claude, "Exclu selon les articles 2.1 et 21.3.")
    assert message.unread_citations == ["21.3"]


def test_an_interpretation_s_articles_count_as_read(version, conversation, claude):
    make_note(
        version.articles.get(number="2.1"),
        version.articles.get(number="1.1.2"),
        title="Case 7",
        text="Twice.",
    )
    message = _ask_citing(conversation, claude, "Voir l'article 1.1.2.")
    assert message.unread_citations == []


def test_a_copy_is_not_flagged_again(version, conversation, claude):
    claude.script = [("Exclu selon l'article 21.3.", [cite(0, 1)])]
    ask(conversation, "splashes")
    second = other_conversation()
    ask(second, "splashes")
    copy = answered(second)
    assert copy.reused
    assert copy.unread_citations == []
    flagged = Message.objects.exclude(unread_citations=[])
    assert list(flagged) == [answered(conversation)]


def test_a_failing_check_never_fails_the_answer(
    version, conversation, claude, monkeypatch, caplog
):
    def broken(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(citecheck, "unread", broken)
    claude.script = [("Exclu selon l'article 21.3.", [cite(0, 1)])]
    with caplog.at_level(logging.ERROR):
        events = ask(conversation)
    assert events[-1][0] == "done"
    message = answered(conversation)
    assert message.text.startswith("Exclu")
    assert message.unread_citations == []
    assert "Citation check failed" in caplog.text


def test_the_check_changes_nothing_sent_to_claude(version, conversation, claude):
    _ask_citing(conversation, claude, "Exclu selon l'article 21.3.")
    [call] = claude.calls
    assert call["system"] == answer.CACHED_SYSTEM
    assert call["messages"][-1]["content"][-1]["text"] == answer.LANGUAGE_REMINDER


def test_a_not_covered_answer_is_not_flagged(version, conversation, claude):
    ask(conversation, "tiramisu")
    assert answered(conversation).unread_citations == []
