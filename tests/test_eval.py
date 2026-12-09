# ruff: noqa: F401, F811 (imported fixtures)
"""`run_eval`: does the search find the articles it should? (no paid call)"""

from __future__ import annotations

import io

import pytest
from django.core.management import CommandError, call_command

from apps.chat.models import Conversation
from apps.rules.models import RuleSource, RuleVersion
from tests.factories import make_user
from tests.test_answer import claude, version

pytestmark = pytest.mark.django_db
EXTRACT = "tests/fixtures/extrait-fictif.md"


def run(*args: str) -> str:
    out = io.StringIO()
    call_command("run_eval", *args, stdout=out)
    return out.getvalue()


@pytest.fixture
def questions(tmp_path):
    def write(text: str) -> str:
        path = tmp_path / "q.yaml"
        path.write_text(text, encoding="utf-8")
        return str(path)

    return write


def test_the_given_questions_find_their_articles_in_the_extract() -> None:
    report = run("--rules", EXTRACT)
    assert "Recall@8: 100 %" in report
    assert "Without embeddings" in report
    # Tried, then forgotten.
    assert not RuleSource.objects.exists()


def test_trying_a_file_leaves_the_rules_in_force(version) -> None:
    run("--rules", EXTRACT)
    assert list(RuleVersion.objects.filter(active=True)) == [version]


def test_the_report_gives_recall_rank_and_what_was_missed(version, questions) -> None:
    file = questions(
        "- {question: article 2.2, articles: ['2.2']}\n"
        "- {question: article 2.1, articles: ['2.1', '1.1.2', '9.9']}\n"
    )
    report = run(file, "--k", "1")
    assert "Recall@1: 50 %" in report  # 2 of the 4 articles expected
    assert "Mean rank: 1.0" in report
    assert "missed 1.1.2" in report
    assert "unknown 9.9" in report  # a mistake in the questions


def test_answers_are_asked_only_on_demand_and_leave_nothing(
    version,
    claude,
    questions,
) -> None:
    file = questions("- {question: splashes, articles: ['2.1']}\n")
    run(file)
    assert not claude.calls
    make_user("u@x.be")
    assert "Oui. [1]" in run(file, "--answers", "--user", "u@x.be")
    assert len(claude.calls) == 1 and not Conversation.objects.exists()


@pytest.mark.parametrize(
    "args",
    [
        ("--answers",),
        ("--answers", "--user", "nobody@x.be"),
        ("--rules", EXTRACT, "--answers", "--user", "u@x.be"),
        ("--rules", "no-such-file.md"),
        ("no-such-file.yaml",),
        ("--k", "0"),
        (),  # no rules in force
    ],
)
def test_bad_arguments_are_refused(args) -> None:
    make_user("u@x.be")
    with pytest.raises(CommandError):
        run(*args)


@pytest.mark.parametrize(
    "text", ["", "x", "- x", "- {question: x}", "- {question: x, articles: 2.1}", "- ["]
)
def test_bad_questions_are_refused(version, questions, text) -> None:
    with pytest.raises(CommandError):
        run(questions(text))


def test_trying_a_file_keeps_no_copy_and_pays_nothing(
    settings, tmp_path, monkeypatch
) -> None:
    settings.MEDIA_ROOT = tmp_path

    def paid(*_a, **_kw):
        raise AssertionError("embedding asked")

    monkeypatch.setattr("apps.search.search.embed", paid)
    run("--rules", EXTRACT)
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
