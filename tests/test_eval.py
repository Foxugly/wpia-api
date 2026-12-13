# ruff: noqa: F401, F811 (imported fixtures)
"""`run_eval`: does the search find the articles it should? (no paid call)"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command

from apps.chat.models import Conversation
from apps.rules.models import RuleArticle, RuleSource, RuleVersion
from apps.rules.services import set_included
from apps.search.management.commands.run_eval import (
    ANY,
    QUESTIONS,
    Case,
    failures,
    load_cases,
    percentile,
    scores,
    suggest_distance,
)
from tests.factories import make_user
from tests.test_answer import claude, version

pytestmark = pytest.mark.django_db
EXTRACT = "tests/fixtures/extrait-fictif.md"
INVENTED = "tests/fixtures/questions-fictif.yaml"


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
    report = run(INVENTED, "--rules", EXTRACT, "--min-recall", "1", "--min-mrr", "0.9")
    assert "Recall@8: 100 %" in report
    assert "Without embeddings" in report
    # Tried, then forgotten.
    assert not RuleSource.objects.exists()


def test_trying_a_file_leaves_the_rules_in_force(version) -> None:
    run(INVENTED, "--rules", EXTRACT)
    assert list(RuleVersion.objects.filter(active=True)) == [version]


def test_the_report_gives_recall_rank_and_what_was_missed(version, questions) -> None:
    file = questions(
        "- {question: article 2.2, articles: ['2.2']}\n"
        "- {question: article 2.1, articles: ['2.1', '1.1.2', '9.9']}\n"
    )
    report = run(file, "--k", "1")
    assert "Recall@1: 67 %" in report  # 2 of the 3 articles that exist
    assert "MRR: 1.00" in report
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
        (INVENTED, "--min-recall", "1.5"),
        (INVENTED, "--source", "wa"),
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
    "text",
    [
        "",
        "x",
        "- x",
        "- {question: x}",
        "- {question: x, articles: 2.1}",
        "- {question: x, articles: {wa: 2.1}}",
        "- {question: x, articles: [], language: 2}",
        "- [",
    ],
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
    run(INVENTED, "--rules", EXTRACT)
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


# --- The committed set and the metrics (no rulebook needed) -------------------


def test_the_committed_set_covers_three_languages_and_both_sources() -> None:
    cases = load_cases(QUESTIONS)
    assert len(cases) >= 40
    assert {c.language for c in cases} == {"fr", "nl", "en"}
    assert sum(c.out_of_scope for c in cases) >= 3
    sources = {key for c in cases for key in c.expected}
    assert sources == {"frbn", "world-aquatics"}
    # Numbers only: no rulebook text slips in.
    numbers = [n for c in cases for ns in c.expected.values() for n in ns]
    assert all(len(n) < 20 for n in numbers)


def test_a_plain_list_expects_the_articles_in_any_source(questions) -> None:
    (case,) = load_cases(Path(questions("- {question: q, articles: ['1', 1.2]}")))
    assert (case.expected, case.language) == ({ANY: ["1", "1.2"]}, "?")


def make_case(language: str, expected: dict, ranks: dict) -> Case:
    return Case("q", expected, language, ranks=ranks)


def test_recall_and_mrr_by_language_and_source() -> None:
    cases = [
        make_case("fr", {"a": ["1", "2"], "b": ["1"]}, {("a", "2"): 2, ("b", "1"): 1}),
        make_case("nl", {"a": ["3"]}, {}),
        make_case("nl", {}, {}),  # out of scope: not in the recall
    ]
    table = scores(cases)
    assert (table["all"].expected, table["all"].found) == (4, 2)
    assert table["all"].mrr == pytest.approx((1 / 2 + 1 + 0) / 3)
    assert (table["fr"].recall, table["fr"].mrr) == (pytest.approx(2 / 3), 0.75)
    assert (table["nl"].recall, table["nl"].mrr) == (0, 0)
    assert table["source a"].recall == pytest.approx(1 / 3)
    assert table["source b"].mrr == 1


def test_unknown_numbers_and_sources_not_in_force_are_not_measured() -> None:
    case = make_case("fr", {"a": ["1", "9"], "b": ["1"]}, {("a", "1"): 1})
    case.unknown = [("a", "9")]
    case.skipped = ["b"]
    assert case.measured() == [("a", "1")]
    assert scores([case])["all"].recall == 1


def test_thresholds_name_every_group_under_them() -> None:
    table = scores(
        [
            make_case("fr", {"a": ["1"]}, {("a", "1"): 1}),
            make_case("nl", {"a": ["2"]}, {("a", "2"): 4}),
        ]
    )
    assert failures(table, None, None) == []
    assert failures(table, 1.0, None) == []
    assert failures(table, None, 0.5) == ["MRR nl 0.25 < 0.50"]
    assert set(failures(table, 1.0, 0.7)) == {
        "MRR all 0.62 < 0.70",
        "MRR source a 0.62 < 0.70",
        "MRR nl 0.25 < 0.70",
    }


def test_the_suggested_distance_keeps_95_percent_of_the_right_articles() -> None:
    assert suggest_distance([]) is None
    right = [i / 100 for i in range(1, 101)]  # 0.01 .. 1.00
    assert percentile(right, 0.95) == 0.95
    assert suggest_distance(right) == pytest.approx(0.96)
    assert suggest_distance([0.423]) == pytest.approx(0.44)


def test_under_the_threshold_the_command_fails_after_its_report(
    version, questions
) -> None:
    file = questions("- {question: article 2.1, articles: ['2.1', '1.1.2']}\n")
    with pytest.raises(CommandError, match="recall all 0.50 < 0.80"):
        run(file, "--k", "1", "--min-recall", "0.8")
    assert "Recall@1: 50 %" in run(file, "--k", "1", "--min-recall", "0.5")


def test_sources_are_matched_by_slug_or_alias(version, questions) -> None:
    file = questions(
        "- {question: article 2.1, language: en,"
        " articles: {world: ['2.1'], other: ['1.1']}}\n"
    )
    report = run(file)
    assert "Not in force, not measured: other, world" in report
    with pytest.raises(CommandError, match="No expected article"):
        run(file, "--min-recall", "0.5")
    report = run(file, "--source", "world=wa", "--min-recall", "1")
    assert "world 2.1 at rank 1" in report
    assert "| source world | 1 | 100 % | 1.00 |" in report
    assert "| en | 1 | 100 % | 1.00 |" in report


def test_a_point_read_in_its_rule_is_found_as_its_rule(version, questions) -> None:
    # 1.1.1 is read as part of 1.1 (« The goal posts must be: »).
    set_included(RuleArticle.objects.get(version=version, number="1.1.1"), True)
    report = run(questions("- {question: goal posts white, articles: ['1.1.1']}\n"))
    assert "1.1.1 at rank 1" in report


def test_with_embeddings_the_distances_and_a_threshold_are_reported(
    version, questions, settings
) -> None:
    settings.VOYAGE_API_KEY = "k"
    file = questions(
        "- {question: article 2.1, articles: ['2.1']}\n"
        "- {question: the weather, articles: []}\n"
    )
    report = run(file)
    assert "Without embeddings" not in report
    assert "| expected articles | 1 | 1.000 |" in report
    assert "| closest, out of scope | 1 | 1.000 |" in report
    assert "Suggested: 1.01 (keeps 1/1 expected articles" in report


def test_the_articles_read_as_an_answer_reads_them(version, questions) -> None:
    from apps.rules.services import activate, import_rules
    from tests.test_answer import RULES

    frbn = RuleSource.objects.create(slug="frbn", name="FRBN", priority=200)
    activate(
        import_rules(
            frbn, edition="2031", language="fr", data=RULES.encode(), name="f.md"
        ).version
    )
    file = questions("- {question: article 2.1, articles: {frbn: ['2.1']}}\n")
    # The search alone gives World Aquatics' 2.1 first (priority), alone at k=1...
    raw = run(file, "--k", "1", "--raw-search")
    assert "Mode: raw search" in raw
    assert "missed frbn 2.1" in raw
    # ...but an answer reads the FRBN's 2.1 with it (counterparts).
    report = run(file, "--k", "1")
    assert "Mode: as an answer" in report
    assert "frbn 2.1 at rank 2" in report
    assert "Passages read: 2.0 on average, 2 at most" in report
    assert run(file, "--k", "1", "--as-answer") == report


def test_the_variant_is_reported(version, questions) -> None:
    report = run(questions("- {question: article 2.1, articles: ['2.1']}\n"))
    assert "- Variant: fused order, French first" in report


def test_rerank_is_measured_on_demand(version, questions, settings, monkeypatch):
    calls = []

    def rerank(query, documents, **_kw):
        calls.append(query)
        return list(reversed(range(len(documents))))

    monkeypatch.setattr("apps.search.search.rerank", rerank)
    file = questions("- {question: the goal posts, articles: ['1.1']}\n")
    settings.VOYAGE_API_KEY = "k"
    run(file)
    assert calls == []
    report = run(file, "--rerank")
    assert calls == ["the goal posts"]
    assert "- Variant: reranked, French first" in report


def test_each_question_in_its_language_on_demand(version, questions) -> None:
    from apps.rules.services import activate, import_rules
    from tests.test_answer import RULES

    frbn = RuleSource.objects.create(slug="frbn", name="FRBN", priority=200)
    for language in ("fr", "nl"):
        activate(
            import_rules(
                frbn,
                edition="2031",
                language=language,
                data=RULES.encode(),
                name=f"{language}.md",
            ).version
        )
    file = questions(
        "- {question: article 2.1, language: nl, articles: {frbn: ['2.1']}}\n"
    )
    report = run(file, "--reader-language")
    assert "- Variant: fused order, each question's language" in report
    assert "frbn 2.1 at rank" in report and "missed" not in report


def test_a_national_provision_is_expected_under_either_name(version, questions):
    from apps.rules.services import activate, import_rules
    from tests.test_answer import RULES

    frbn = RuleSource.objects.create(slug="frbn", name="FRBN", priority=200)
    notes = {"fr": "FRBN 1.- En Belgique, blanc.", "nl": "KBZB 1.- In Belgie, wit."}
    for language, note in notes.items():
        data = RULES.replace("1.1.2 rigid.", f"1.1.2 rigid.\n\n{note}")
        activate(
            import_rules(
                frbn,
                edition="2031",
                language=language,
                data=data.encode(),
                name=f"{language}.md",
            ).version
        )
    file = questions(
        "- {question: kbzb 1, language: nl, articles: {frbn: ['FRBN 1']}}\n"
    )
    report = run(file, "--reader-language")
    assert "frbn FRBN 1 at rank" in report and "unknown" not in report
