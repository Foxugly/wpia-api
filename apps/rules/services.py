"""Import a rulebook (idempotent, versioned) and choose the active version."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date

from django.conf import settings
from django.contrib.postgres.search import SearchVector
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import QuerySet

from apps.api.errors import ServiceError
from apps.rules.models import Interpretation, RuleArticle, RuleSource, RuleVersion
from apps.rules.parser import ParsedRules, ParseError, parse_rules, split_text
from apps.search.embeddings import embed
from apps.search.models import TEXT_CONFIG, Chunk


@dataclass
class ImportResult:
    version: RuleVersion
    #: False: this very file was already imported.
    changed: bool
    parsed: ParsedRules | None = None
    embedded: int = 0
    reused: int = 0


def parse(data: bytes, name: str) -> ParsedRules:
    try:
        return parse_rules(data, name)
    except ParseError as exc:
        raise ServiceError("invalid_file", str(exc)) from exc


def import_rules(
    source: RuleSource,
    *,
    edition: str,
    language: str,
    data: bytes,
    name: str,
    valid_from: date | None = None,
    valid_to: date | None = None,
    with_embeddings: bool = True,
    force: bool = False,
) -> ImportResult:
    """Write the file's articles as `edition`, inactive until someone activates it.

    The same file again changes nothing (missing embeddings are still computed).
    Another file replaces an inactive edition; an active one is refused."""
    if language not in TEXT_CONFIG:
        raise ServiceError("invalid_language", "Language: en, fr or nl.")
    digest = hashlib.sha256(data).hexdigest()
    key = {"source": source, "language": language, "edition": edition}
    existing = RuleVersion.objects.filter(
        **key, sha256=digest, state=RuleVersion.READY
    ).first()
    if existing and not force:
        result = ImportResult(existing, changed=False)
    else:
        parsed = parse(data, name)
        with transaction.atomic():
            # The source row serialises imports and activations.
            RuleSource.objects.select_for_update().get(pk=source.pk)
            version = RuleVersion.objects.filter(**key).first() or RuleVersion(**key)
            if version.active:
                raise ServiceError(
                    "version_active",
                    "This edition is active: import the file as another edition.",
                )
            version.state = RuleVersion.READY
            version.error = ""
            version.sha256 = digest
            version.file_name = name[:255]
            version.valid_from = valid_from or version.valid_from
            version.valid_to = valid_to or version.valid_to
            extension = name.rsplit(".", 1)[-1].lower()
            version.file.save(
                f"{digest[:16]}.{extension}", ContentFile(data), save=False
            )
            version.save()
            _write_articles(version, parsed)
        result = ImportResult(version, changed=True, parsed=parsed)
    # After the commit: a failing embedding service never loses the import.
    if with_embeddings:
        result.embedded, result.reused = embed_version(result.version)
    return result


def _context(article: RuleArticle) -> list[str]:
    """The section, then the start of each parent article: « white; and » means
    nothing without « The goal posts must be: »."""
    lines: list[str] = []
    parent = article.parent
    while parent:
        start = parent.title or parent.text.split("\n", 1)[0][:300]
        lines.insert(0, f"{parent.number} {start}".strip())
        parent = parent.parent
    return [article.section, *lines]


def _write_articles(version: RuleVersion, parsed: ParsedRules) -> None:
    # Embeddings of the articles about to be replaced, kept when the text is the same.
    known = {
        (digest, model): vector
        for digest, model, vector in Chunk.objects.filter(article__version=version)
        .exclude(embedding=None)
        .values_list("text_hash", "embedding_model", "embedding")
    }
    version.articles.all().delete()
    by_number: dict[str, RuleArticle] = {}
    for position, item in enumerate(parsed.articles):
        by_number[item.number] = RuleArticle.objects.create(
            version=version,
            number=item.number,
            title=item.title,
            section=item.section,
            parent=by_number[item.parent] if item.parent else None,
            position=position,
            text=item.text,
        )
    model = settings.VOYAGE_MODEL
    chunks = []
    for article in by_number.values():
        heading = f"{article.number} {article.title}".strip()
        context = _context(article)
        for position, piece in enumerate(split_text(article.text)):
            # What is searched: the piece under its number, headings and parents.
            # What is shown is always the article's own text.
            text = "\n".join(p for p in (*context, heading, piece) if p)
            digest = hashlib.sha256(text.encode()).hexdigest()
            vector = known.get((digest, model))
            chunks.append(
                Chunk(
                    article=article,
                    position=position,
                    text=text,
                    text_hash=digest,
                    embedding=vector,
                    embedding_model=model if vector is not None else "",
                )
            )
    Chunk.objects.bulk_create(chunks)
    Chunk.objects.filter(article__version=version).update(
        search=SearchVector("text", config=TEXT_CONFIG[version.language])
    )


def _not_embedded(version: RuleVersion) -> QuerySet[Chunk]:
    return Chunk.objects.filter(article__version=version).exclude(
        embedding__isnull=False, embedding_model=settings.VOYAGE_MODEL
    )


def embed_version(version: RuleVersion) -> tuple[int, int]:
    """Give every chunk its embedding: (computed, reused from the same text)."""
    return _embed_chunks(_not_embedded(version))


def _embed_chunks(chunks: QuerySet[Chunk]) -> tuple[int, int]:
    model = settings.VOYAGE_MODEL
    todo = list(chunks)
    known = dict(
        Chunk.objects.filter(
            text_hash__in={c.text_hash for c in todo}, embedding_model=model
        )
        .exclude(embedding=None)
        .values_list("text_hash", "embedding")
    )
    missing = {c.text_hash: c.text for c in todo if c.text_hash not in known}
    if missing:
        vectors = embed(list(missing.values()), "document")
        known.update(zip(missing, vectors, strict=True))
    for chunk in todo:
        chunk.embedding = known[chunk.text_hash]
        chunk.embedding_model = model
    Chunk.objects.bulk_update(todo, ["embedding", "embedding_model"], batch_size=200)
    return len(missing), len(todo) - len(missing)


def activate(version: RuleVersion) -> None:
    """Make this the version the assistant answers from."""
    with transaction.atomic():
        RuleSource.objects.select_for_update().get(pk=version.source_id)
        version.refresh_from_db()
        if version.state != RuleVersion.READY or not version.articles.exists():
            raise ServiceError("version_not_ready", "This version is not ready.")
        if _not_embedded(version).exists():
            raise ServiceError(
                "embeddings_missing", "Compute the embeddings of this version first."
            )
        RuleVersion.objects.filter(
            source=version.source, language=version.language, active=True
        ).update(active=False)
        version.active = True
        version.save(update_fields=["active", "updated_at"])


def index_interpretation(interpretation: Interpretation) -> None:
    """Make an interpretation searchable (call it after each change)."""
    article = interpretation.article
    heading = f"{article.number} {article.title}".strip()
    chunks = []
    for position, piece in enumerate(split_text(interpretation.text)):
        text = "\n".join([heading, interpretation.title, piece])
        digest = hashlib.sha256(text.encode()).hexdigest()
        chunks.append(
            Chunk(
                interpretation=interpretation,
                position=position,
                text=text,
                text_hash=digest,
            )
        )
    with transaction.atomic():
        interpretation.chunks.all().delete()
        Chunk.objects.bulk_create(chunks)
        interpretation.chunks.update(
            search=SearchVector("text", config=TEXT_CONFIG[article.version.language])
        )
    # After the commit: without its embedding, its words still find it.
    _embed_chunks(interpretation.chunks.filter(embedding=None))
