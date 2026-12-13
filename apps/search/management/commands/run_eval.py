"""Search regression check: known questions, the articles they need, and how far.

Run on the box after an import or a search change (README, « Évaluer la recherche »).
`--from-db` adds the questions saved from the administration (« Ajouter au jeu de
test », `EvalCase`): the file stays as it is.
Without embeddings (CI, `--rules`), only the words and numbers are measured."""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Min, Q
from pgvector.django import CosineDistance

from apps.api.errors import ServiceError
from apps.chat.answer import ask
from apps.chat.models import Conversation, Message
from apps.rules.models import RuleArticle, RuleSource, RuleVersion
from apps.rules.services import import_rules
from apps.rules.tree import reader
from apps.search import search as searching
from apps.search.models import Chunk, EvalCase
from apps.search.search import (
    Hit,
    counterparts,
    national_spellings,
    query_text,
    search,
    searched_versions,
)

QUESTIONS = Path(settings.BASE_DIR) / "eval" / "questions.yaml"
#: Expected articles in any source (a plain list in the file).
ANY = "*"


@dataclass
class Case:
    question: str
    #: Source key (a slug, or ANY) > article numbers, as written in the file.
    expected: dict[str, list[str]]
    language: str = "?"
    #: (source key, number) > rank of the first hit on it.
    ranks: dict[tuple[str, str], int] = field(default_factory=dict)
    #: Expected numbers that no searched version has (a mistake in the file).
    unknown: list[tuple[str, str]] = field(default_factory=list)
    #: Source keys not in force: their expectations are not measured.
    skipped: list[str] = field(default_factory=list)
    #: Cosine distances of the expected articles / of the other hits read.
    right: list[float] = field(default_factory=list)
    wrong: list[float] = field(default_factory=list)
    #: Out of scope: how many hits, and the closest passage by meaning.
    hits: int = 0
    closest: float | None = None
    answer: str = ""

    @property
    def out_of_scope(self) -> bool:
        return not any(self.expected.values())

    def measured(self) -> list[tuple[str, str]]:
        """The (source, number) pairs that count in the recall."""
        bad = {*self.unknown}
        return [
            (key, number)
            for key, numbers in self.expected.items()
            if key not in self.skipped
            for number in numbers
            if (key, number) not in bad
        ]

    @property
    def missed(self) -> list[tuple[str, str]]:
        return [pair for pair in self.measured() if pair not in self.ranks]

    def first_rank(self, key: str) -> int | None:
        ranks = [r for (k, _), r in self.ranks.items() if k == key]
        return min(ranks) if ranks else None


def load_cases(path: Path) -> list[Case]:
    """The questions of the file, checked."""
    try:
        rows = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise CommandError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(rows, list) or not rows:
        raise CommandError(f"{path}: a list of questions is expected")
    out = []
    for row in rows:
        articles = row.get("articles") if isinstance(row, dict) else None
        if isinstance(articles, list):
            articles = {ANY: articles}
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("question"), str)
            or not isinstance(articles, dict)
            or not all(
                isinstance(k, str) and isinstance(v, list) for k, v in articles.items()
            )
            or not isinstance(row.get("language", ""), str)
        ):
            raise CommandError(f"{path}: question and articles expected in {row!r}")
        expected = {
            key: list(dict.fromkeys(str(n) for n in numbers))
            for key, numbers in articles.items()
        }
        out.append(Case(row["question"], expected, row.get("language") or "?"))
    return out


def db_cases() -> list[Case]:
    """The questions saved from the administration, the oldest first."""
    return [
        Case(
            row.question,
            {key: [str(n) for n in numbers] for key, numbers in row.articles.items()},
            row.language or "?",
        )
        for row in EvalCase.objects.order_by("created_at", "pk")
    ]


@dataclass
class Score:
    """Recall@k and mean reciprocal rank of a group of cases."""

    expected: int = 0
    found: int = 0
    reciprocal: list[float] = field(default_factory=list)

    @property
    def recall(self) -> float | None:
        return self.found / self.expected if self.expected else None

    @property
    def mrr(self) -> float | None:
        return statistics.fmean(self.reciprocal) if self.reciprocal else None


def scores(cases: list[Case]) -> dict[str, Score]:
    """« all », then each language (« fr ») and each source (« source frbn »)."""
    out: dict[str, Score] = defaultdict(Score)
    for case in cases:
        for key in {k for k, _ in case.measured()}:
            pairs = [p for p in case.measured() if p[0] == key]
            found = sum(1 for p in pairs if p in case.ranks)
            rank = case.first_rank(key)
            groups = ["all", case.language]
            if key != ANY:
                groups.append(f"source {key}")
            for group in groups:
                out[group].expected += len(pairs)
                out[group].found += found
                out[group].reciprocal.append(1 / rank if rank else 0.0)
    return dict(out)


def percentile(values: list[float], share: float) -> float:
    """Nearest-rank percentile (`share` in 0..1) of a non-empty list."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def suggest_distance(right: list[float]) -> float | None:
    """A SEARCH_MAX_DISTANCE keeping 95 % of the right articles, rounded up."""
    if not right:
        return None
    return math.ceil(percentile(right, 0.95) * 100) / 100 + 0.01


def failures(
    table: dict[str, Score], min_recall: float | None, min_mrr: float | None
) -> list[str]:
    """Every group under a threshold."""
    out = []
    for group, score in table.items():
        if min_recall is not None and (score.recall or 0) < min_recall:
            out.append(f"recall {group} {score.recall or 0:.2f} < {min_recall:.2f}")
        if min_mrr is not None and (score.mrr or 0) < min_mrr:
            out.append(f"MRR {group} {score.mrr or 0:.2f} < {min_mrr:.2f}")
    return out


def _share(value: str) -> float:
    number = float(value)
    if not 0 <= number <= 1:
        raise ValueError(value)
    return number


def _alias(value: str) -> tuple[str, str]:
    key, sep, slug = value.partition("=")
    if not sep or not key or not slug:
        raise ValueError(value)
    return key, slug


class Command(BaseCommand):
    help = "Measure the search on known questions (Markdown report)."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("questions", type=Path, nargs="?", default=QUESTIONS)
        parser.add_argument("--k", type=int, default=8, help="results read")
        parser.add_argument(
            "--rules",
            type=Path,
            help="try this file alone, by its words only; nothing is kept",
        )
        parser.add_argument(
            "--answers", action="store_true", help="ask Claude too (paid)"
        )
        parser.add_argument("--user", help="e-mail the paid calls are counted on")
        parser.add_argument(
            "--from-db",
            dest="from_db",
            action="store_true",
            help="add the questions saved from the administration (EvalCase)",
        )
        parser.add_argument(
            "--source",
            type=_alias,
            action="append",
            default=[],
            metavar="KEY=SLUG",
            help="the source the file calls KEY has this slug in the database",
        )
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--as-answer",
            dest="as_answer",
            action="store_true",
            default=True,
            help="measure what an answer reads: the hits and their counterparts "
            "in the other rulebooks (default)",
        )
        mode.add_argument(
            "--raw-search",
            dest="as_answer",
            action="store_false",
            help="measure the search alone (its k results)",
        )
        parser.add_argument(
            "--rerank",
            action="store_true",
            help="let the reranker order the results (paid, about $0.0005 a "
            "question), whatever SEARCH_RERANK says",
        )
        parser.add_argument(
            "--reader-language",
            dest="reader_language",
            action="store_true",
            help="search each question in its own language where a rulebook has "
            "that edition (instead of French first)",
        )
        parser.add_argument(
            "--min-recall",
            type=_share,
            help="fail (exit 1) if the recall of any group is lower (0..1)",
        )
        parser.add_argument(
            "--min-mrr",
            type=_share,
            help="fail (exit 1) if the mean reciprocal rank of any group is lower",
        )

    def handle(self, *args: Any, **opts: Any) -> None:
        if opts["k"] < 1:
            raise CommandError("--k must be at least 1")
        if opts["rules"] and opts["answers"]:
            raise CommandError("--answers works on the rules in force only")
        cases = load_cases(opts["questions"])
        if opts["from_db"]:
            cases += db_cases()
        aliases = dict(opts["source"])
        user = None
        if opts["answers"]:
            user = get_user_model().objects.filter(email=opts["user"] or "").first()
            if user is None:
                raise CommandError("--answers needs --user, an existing account")
        meaning = not opts["rules"] and bool(settings.VOYAGE_API_KEY)
        as_answer = opts["as_answer"]
        variant = {
            "rerank": opts["rerank"] and meaning,
            "reader_language": opts["reader_language"],
        }
        if opts["rules"]:
            with transaction.atomic():
                copy = self._try(opts["rules"])
                self._measure(
                    cases, opts["k"], aliases, meaning=False, as_answer=as_answer
                )
                transaction.set_rollback(True)
                # A rollback does not undo the copy of the file.
                copy.delete(save=False)
        else:
            self._measure(
                cases,
                opts["k"],
                aliases,
                meaning=meaning,
                as_answer=as_answer,
                **variant,
            )
        for case in cases if user else []:
            case.answer = self._answer(case.question, user)
        table = scores(cases)
        self._report(
            cases, table, opts["k"], meaning=meaning, as_answer=as_answer, **variant
        )
        thresholds = opts["min_recall"], opts["min_mrr"]
        if not table and thresholds != (None, None):
            raise CommandError("No expected article was measured")
        if failed := failures(table, opts["min_recall"], opts["min_mrr"]):
            raise CommandError("Under the thresholds: " + "; ".join(failed))

    def _try(self, path: Path) -> Any:
        if not path.is_file():
            raise CommandError(f"No such file: {path}")
        RuleVersion.objects.update(active=False)
        source = RuleSource.objects.create(slug="run-eval", name="run_eval")
        try:
            result = import_rules(
                source,
                edition="run_eval",
                language="en",
                data=path.read_bytes(),
                name=path.name,
                with_embeddings=False,
            )
        except ServiceError as exc:
            raise CommandError(f"{exc.code}: {exc.detail}") from exc
        RuleVersion.objects.filter(pk=result.version.pk).update(active=True)
        return result.version.file

    def _measure(
        self,
        cases: list[Case],
        k: int,
        aliases: dict[str, str],
        meaning: bool,
        as_answer: bool = True,
        rerank: bool = False,
        reader_language: bool = False,
    ) -> None:
        versions = searched_versions()
        if not versions:
            raise CommandError("No rules in force")
        by_slug = {v.source.slug: v for v in versions}
        for case in cases:
            language = case.language if reader_language else None
            if language:
                versions = searched_versions(language)
                by_slug = {v.source.slug: v for v in versions}
            # (key, number) > the number of the article that is read (its rule).
            targets: dict[tuple[str, str], tuple[int, str]] = {}
            for key, numbers in case.expected.items():
                if key == ANY:
                    chosen = versions
                elif version := by_slug.get(aliases.get(key, key)):
                    chosen = [version]
                else:
                    case.skipped.append(key)
                    continue
                for number in numbers:
                    article = (
                        RuleArticle.objects.filter(
                            version__in=chosen, number__in=national_spellings(number)
                        )
                        .select_related("parent")
                        .first()
                    )
                    if article is None:
                        case.unknown.append((key, number))
                        continue
                    read = reader(article)
                    targets[key, number] = (read.version_id, read.number)
            vector = None
            if meaning:
                terms = searching._english_terms(case.question)
                try:
                    text = query_text(case.question, terms)
                    vector = searching.embed([text], "query")[0]
                except ServiceError as exc:
                    raise CommandError(f"Embeddings: {exc.code}") from exc
            hits = search(
                case.question,
                limit=k,
                meaning=meaning,
                vector=vector,
                rerank=rerank,
                language=language,
            )
            if as_answer:
                # What an answer reads (apps.chat.answer._find): beyond k.
                hits = counterparts(hits, language=language)
            case.hits = len(hits)
            right_hits = set()
            for rank, hit in enumerate(hits, 1):
                for pair, (version_id, number) in targets.items():
                    if hit.version.pk == version_id and number in hit.numbers:
                        case.ranks.setdefault(pair, rank)
                        right_hits.add(id(hit))
            if vector is None:
                continue
            for version_id, number in set(targets.values()):
                distance = _distance(
                    Chunk.objects.filter(
                        article__version=version_id, article__number=number
                    ),
                    vector,
                )
                if distance is not None:
                    case.right.append(distance)
            for hit in hits:
                if id(hit) not in right_hits:
                    distance = _distance(_chunks_of(hit), vector)
                    if distance is not None:
                        case.wrong.append(distance)
            if case.out_of_scope:
                case.closest = _distance(
                    Chunk.objects.filter(
                        Q(article__version__in=versions)
                        | Q(interpretation__version__in=versions)
                    ),
                    vector,
                )

    def _answer(self, question: str, user: Any) -> str:
        conversation = Conversation.objects.create(user=user, title="run_eval")
        pk = conversation.pk
        try:
            for kind, data in ask(conversation, question):
                if kind == "error":
                    return f"ERROR {data['code']}"
                if kind == "done":
                    return Message.objects.get(pk=data["message"]).text
            return ""
        finally:
            Conversation.objects.filter(pk=pk).delete()

    def _report(
        self,
        cases: list[Case],
        table: dict[str, Score],
        k: int,
        meaning: bool,
        as_answer: bool = True,
        rerank: bool = False,
        reader_language: bool = False,
    ) -> None:
        lines = ["# Search evaluation", ""]
        lines.append(
            "- Variant: "
            + ("reranked" if rerank else "fused order")
            + ", "
            + ("each question's language" if reader_language else "French first")
        )
        if as_answer:
            lines.append(
                f"- Mode: as an answer reads them (the {k} first results, and the "
                "same numbers in the other rulebooks); --raw-search for the search "
                "alone"
            )
        else:
            lines.append(f"- Mode: raw search (its {k} first results)")
        if read := [c.hits for c in cases]:
            lines.append(
                f"- Passages read: {sum(read) / len(read):.1f} on average, "
                f"{max(read)} at most"
            )
        lines.append("")
        if not meaning:
            lines += ["**Without embeddings**: the search by meaning is off.", ""]
        if "all" in table:
            score = table["all"]
            lines.append(f"- Recall@{k}: {100 * (score.recall or 0):.0f} %")
            lines.append(f"- MRR: {score.mrr or 0:.2f}")
        skipped = sorted({key for c in cases for key in c.skipped})
        if skipped:
            lines.append(
                f"- Not in force, not measured: {', '.join(skipped)} "
                "(--source KEY=SLUG if the slug differs)"
            )
        lines += ["", f"| Group | Expected | Recall@{k} | MRR |", "|---|---|---|---|"]
        for group, score in sorted(table.items(), key=lambda kv: kv[0] != "all"):
            lines.append(
                f"| {group} | {score.expected} | {100 * (score.recall or 0):.0f} % "
                f"| {score.mrr or 0:.2f} |"
            )
        lines += self._distances(cases) if meaning else []
        lines += ["", "| Question | Expected | Result |", "|---|---|---|"]
        for c in cases:
            expected = [
                _name(k, n) for k, numbers in c.expected.items() for n in numbers
            ]
            found = [f"{_name(*pair)} at rank {r}" for pair, r in c.ranks.items()]
            found += [f"missed {_name(*pair)}" for pair in c.missed]
            found += [f"unknown {_name(*pair)}" for pair in c.unknown]
            if c.out_of_scope:
                found.append(f"{c.hits} hits")
                if c.closest is not None:
                    found.append(f"closest {c.closest:.3f}")
            question = c.question.replace("|", "/")
            lines.append(
                f"| {question} | {', '.join(expected) or '(none)'} "
                f"| {', '.join(found) or '-'} |"
            )
        for c in cases:
            if c.answer:
                lines += ["", f"## {c.question}", "", c.answer]
        self.stdout.write("\n".join(lines))

    def _distances(self, cases: list[Case]) -> list[str]:
        right = [d for c in cases for d in c.right]
        wrong = [d for c in cases for d in c.wrong]
        outside = [c.closest for c in cases if c.closest is not None]
        lines = [
            "",
            "## Cosine distances",
            "",
            "| Passages | Count | Min | Median | 90 % | Max |",
            "|---|---|---|---|---|---|",
        ]
        for name, values in (
            ("expected articles", right),
            ("other hits", wrong),
            ("closest, out of scope", outside),
        ):
            if values:
                lines.append(
                    f"| {name} | {len(values)} | {min(values):.3f} "
                    f"| {statistics.median(values):.3f} "
                    f"| {percentile(values, 0.9):.3f} | {max(values):.3f} |"
                )
            else:
                lines.append(f"| {name} | 0 | - | - | - | - |")
        current = settings.SEARCH_MAX_DISTANCE
        lines += ["", f"- SEARCH_MAX_DISTANCE now: {current:.2f}"]
        if (suggested := suggest_distance(right)) is not None:
            kept = sum(1 for d in right if d < suggested)
            lines.append(
                f"- Suggested: {suggested:.2f} (keeps {kept}/{len(right)} expected "
                f"articles, {sum(1 for d in wrong if d < suggested)}/{len(wrong)} "
                f"other hits, {sum(1 for d in outside if d < suggested)}"
                f"/{len(outside)} out-of-scope questions)"
            )
        return lines


def _name(key: str, number: str) -> str:
    return number if key == ANY else f"{key} {number}"


def _chunks_of(hit: Hit) -> Any:
    if hit.article is not None:
        return Chunk.objects.filter(article=hit.article)
    return Chunk.objects.filter(interpretation=hit.interpretation)


def _distance(chunks: Any, vector: list[float]) -> float | None:
    """The distance of the closest of these passages (same model only)."""
    value = (
        chunks.filter(embedding_model=settings.VOYAGE_MODEL)
        .exclude(embedding=None)
        .aggregate(best=Min(CosineDistance("embedding", vector)))["best"]
    )
    return None if value is None else float(value)
