from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from apps.api.errors import ServiceError
from apps.rules.models import RuleSource
from apps.rules.parser import ParsedRules
from apps.rules.services import activate, import_rules, parse


class Command(BaseCommand):
    help = (
        "Import a rulebook (PDF, Markdown or text), cut by article. Run with "
        "--dry-run first and review the list. Re-runnable."
    )

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("file", type=Path)
        parser.add_argument("--source", required=True, help="slug, e.g. world-aquatics")
        parser.add_argument("--source-name", help="creates the source if it is new")
        parser.add_argument("--edition", required=True)
        parser.add_argument("--language", required=True, choices=["en", "fr", "nl"])
        parser.add_argument("--valid-from", type=date.fromisoformat)
        parser.add_argument("--valid-to", type=date.fromisoformat)
        parser.add_argument("--dry-run", action="store_true", help="write nothing")
        parser.add_argument("--no-embeddings", action="store_true")
        parser.add_argument(
            "--force", action="store_true", help="import again even the same file"
        )
        parser.add_argument("--activate", action="store_true")

    def handle(self, *args: Any, **opts: Any) -> None:
        path: Path = opts["file"]
        if not path.is_file():
            raise CommandError(f"No such file: {path}")
        data = path.read_bytes()
        try:
            if opts["dry_run"]:
                self._report(parse(data, path.name), every=True)
                self.stdout.write("Dry run: nothing written.")
                return
            source = RuleSource.objects.filter(slug=opts["source"]).first()
            if source is None:
                if not opts["source_name"]:
                    raise CommandError("Unknown source: add --source-name to create it")
                source = RuleSource.objects.create(
                    slug=opts["source"], name=opts["source_name"]
                )
            result = import_rules(
                source,
                edition=opts["edition"],
                language=opts["language"],
                data=data,
                name=path.name,
                valid_from=opts["valid_from"],
                valid_to=opts["valid_to"],
                with_embeddings=not opts["no_embeddings"],
                force=opts["force"],
            )
            if result.parsed:
                self._report(result.parsed)
            else:
                self.stdout.write("This file was already imported: nothing changed.")
            self.stdout.write(
                f"Embeddings: {result.embedded} computed, {result.reused} reused."
            )
            if opts["activate"]:
                activate(result.version)
                self.stdout.write(f"Active: {result.version}")
        except ServiceError as exc:
            raise CommandError(f"{exc.code}: {exc.detail}") from exc

    def _report(self, parsed: ParsedRules, every: bool = False) -> None:
        if every:
            for a in parsed.articles:
                start = a.title or a.text.replace("\n", " ")[:70]
                self.stdout.write(f"{a.number:<12} {len(a.text):>5}  {start}")
            for label, lines in (
                ("Before the first article (not imported)", parsed.preamble),
                ("Removed (headers, footers, contents)", parsed.dropped),
            ):
                if lines:
                    self.stdout.write(f"--- {label}: {len(lines)} line(s)")
                    for line in dict.fromkeys(x for x in lines if x.strip()):
                        self.stdout.write(f"    {line[:100]}")
        for warning in parsed.warnings:
            self.stdout.write(self.style.WARNING(f"! {warning}"))
        self.stdout.write(
            f"{len(parsed.articles)} article(s), {len(parsed.warnings)} warning(s)."
        )
