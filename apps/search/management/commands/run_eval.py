from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.api.errors import ServiceError
from apps.chat.answer import ask
from apps.chat.models import Conversation, Message
from apps.rules.models import RuleArticle, RuleSource, RuleVersion
from apps.rules.services import import_rules
from apps.search.search import search, searched_versions

QUESTIONS = Path(settings.BASE_DIR) / "eval" / "questions.yaml"


@dataclass
class Case:
    question: str
    expected: list[str]
    #: The rank of each article found.
    ranks: dict[str, int] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)
    answer: str = ""

    @property
    def missed(self) -> list[str]:
        return [n for n in self.expected if n not in {*self.ranks, *self.unknown}]


def _cases(path: Path) -> list[Case]:
    try:
        rows = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise CommandError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(rows, list) or not rows:
        raise CommandError(f"{path}: a list of questions is expected")
    out = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("question"), str)
            or not isinstance(row.get("articles"), list)
        ):
            raise CommandError(f"{path}: question and articles expected in {row!r}")
        numbers = dict.fromkeys(str(n) for n in row["articles"])
        out.append(Case(row["question"], list(numbers)))
    return out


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

    def handle(self, *args: Any, **opts: Any) -> None:
        if opts["k"] < 1:
            raise CommandError("--k must be at least 1")
        if opts["rules"] and opts["answers"]:
            raise CommandError("--answers works on the rules in force only")
        cases = _cases(opts["questions"])
        user = None
        if opts["answers"]:
            user = get_user_model().objects.filter(email=opts["user"] or "").first()
            if user is None:
                raise CommandError("--answers needs --user, an existing account")
        if opts["rules"]:
            with transaction.atomic():
                copy = self._try(opts["rules"])
                self._measure(cases, opts["k"], meaning=False)
                transaction.set_rollback(True)
                # A rollback does not undo the copy of the file.
                copy.delete(save=False)
        else:
            self._measure(cases, opts["k"])
        for case in cases if user else []:
            case.answer = self._answer(case.question, user)
        self._report(cases, opts["k"], words_only=bool(opts["rules"]))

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

    def _measure(self, cases: list[Case], k: int, meaning: bool = True) -> None:
        versions = searched_versions()
        if not versions:
            raise CommandError("No rules in force")
        numbers = set(
            RuleArticle.objects.filter(version__in=versions).values_list(
                "number", flat=True
            )
        )
        for case in cases:
            case.unknown = [n for n in case.expected if n not in numbers]
            for rank, hit in enumerate(
                search(case.question, limit=k, meaning=meaning), 1
            ):
                if hit.number in case.expected:
                    case.ranks.setdefault(hit.number, rank)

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

    def _report(self, cases: list[Case], k: int, words_only: bool) -> None:
        expected = sum(len(c.expected) for c in cases)
        ranks = [rank for c in cases for rank in c.ranks.values()]
        lines = ["# Search evaluation", ""]
        if words_only or not settings.VOYAGE_API_KEY:
            lines += ["**Without embeddings**: the search by meaning is off.", ""]
        if expected:
            lines.append(f"- Recall@{k}: {100 * len(ranks) / expected:.0f} %")
        if ranks:
            lines.append(f"- Mean rank: {sum(ranks) / len(ranks):.1f}")
        lines += ["", "| Question | Expected | Result |", "|---|---|---|"]
        for c in cases:
            found = [f"{n} at rank {r}" for n, r in c.ranks.items()]
            found += [f"missed {n}" for n in c.missed]
            found += [f"unknown {n}" for n in c.unknown]
            question = c.question.replace("|", "/")
            lines.append(
                f"| {question} | {', '.join(c.expected) or '(none)'} "
                f"| {', '.join(found) or '-'} |"
            )
        for c in cases:
            if c.answer:
                lines += ["", f"## {c.question}", "", c.answer]
        self.stdout.write("\n".join(lines))
