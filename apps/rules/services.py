"""Import a rulebook (idempotent, versioned) and choose the active version."""

from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from django.conf import settings
from django.contrib.postgres.search import SearchVector
from django.core.files.base import ContentFile
from django.db import connections, transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone

from apps.api.errors import ServiceError
from apps.rules.models import (
    EmbeddingJob,
    Interpretation,
    RuleArticle,
    RuleSource,
    RuleVersion,
)
from apps.rules.parser import ParsedRules, ParseError, parse_rules, split_text
from apps.rules.tree import included_points, reader, whole_text
from apps.search.embeddings import embed
from apps.search.models import TEXT_CONFIG, Chunk

LOGGER = logging.getLogger(__name__)

#: A running job silent for this long was killed (a deploy, a restart).
STALE_AFTER = timedelta(minutes=20)
#: Passages embedded per step: the progress is saved after each one.
PROGRESS_BATCH = 64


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


def _known(version: RuleVersion) -> dict[tuple[str, str], Any]:
    """Embeddings already computed in this version, by text: kept for the same text."""
    return {
        (digest, model): vector
        for digest, model, vector in Chunk.objects.filter(article__version=version)
        .exclude(embedding=None)
        .values_list("text_hash", "embedding_model", "embedding")
    }


def _rechunk(
    version: RuleVersion, articles: list[RuleArticle], known: dict[Any, Any]
) -> None:
    """The chunks of these articles, from their whole text; none for an included one."""
    Chunk.objects.filter(article__in=articles).delete()
    included = included_points(version)
    model = settings.VOYAGE_MODEL
    chunks = []
    for article in articles:
        if article.included:
            continue
        heading = f"{article.number} {article.title}".strip()
        context = _context(article)
        for position, piece in enumerate(split_text(whole_text(article, included))):
            # What is searched: the piece under its number, headings and parents.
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
    Chunk.objects.filter(article__in=articles).update(
        search=SearchVector("text", config=TEXT_CONFIG[version.language])
    )


def _write_articles(version: RuleVersion, parsed: ParsedRules) -> None:
    known = _known(version)
    # In place, by number: interpretations and citations keep their article.
    old = {a.number: a for a in version.articles.all()}
    gone = version.articles.exclude(number__in=[a.number for a in parsed.articles])
    # Each article an interpretation is about must stay, even if it has others.
    lost = gone.filter(interpretations__isnull=False).distinct()
    if lost.exists():
        numbers = ", ".join(sorted(a.number for a in lost))
        raise ServiceError(
            "interpretations_lost",
            f"Articles with interpretations are missing from this file: {numbers}",
        )
    by_number: dict[str, RuleArticle] = {}
    for position, item in enumerate(parsed.articles):
        article = old.get(item.number)
        if article is None:
            article = RuleArticle(
                version=version, number=item.number, included=item.included
            )
        # else: the superadmin's choice (included or not) stays.
        article.title = item.title
        article.section = item.section
        article.parent = by_number[item.parent] if item.parent else None
        article.included = article.included and article.parent is not None
        article.position = position
        article.text = item.text
        article.save()
        by_number[item.number] = article
    # Now that no kept article has a deleted parent.
    gone.delete()
    Chunk.objects.filter(article__version=version).delete()
    _rechunk(version, list(by_number.values()), known)


def set_included(article: RuleArticle, included: bool) -> RuleArticle:
    """Read the article as part of its parent's rule, or as a rule of its own."""
    if article.parent_id is None:
        raise ServiceError(
            "article_without_parent", "This article has no parent to be part of."
        )
    version = article.version
    with transaction.atomic():
        RuleSource.objects.select_for_update().get(pk=version.source_id)
        article.refresh_from_db()
        known = _known(version)
        article.included = included
        article.save(update_fields=["included"])
        _rechunk(version, [reader(article.parent), article], known)  # type: ignore[arg-type]
    try:
        embed_version(version)
    except ServiceError as exc:
        # The words and numbers still find it; « Indexer » computes the rest.
        LOGGER.warning("Embeddings after a (dis)association: %s", exc.code)
    return article


def not_embedded(version: RuleVersion) -> QuerySet[Chunk]:
    return Chunk.objects.filter(
        Q(article__version=version) | Q(interpretation__version=version)
    ).exclude(embedding__isnull=False, embedding_model=settings.VOYAGE_MODEL)


def mark_stale() -> None:
    """A running job that made no progress for STALE_AFTER died with its process."""
    EmbeddingJob.objects.filter(
        state=EmbeddingJob.RUNNING, heartbeat__lt=timezone.now() - STALE_AFTER
    ).update(state=EmbeddingJob.FAILED, error="embedding_interrupted")


def _claim(version: RuleVersion) -> int:
    """Start the version's job; its run number. Refused while one is running."""
    mark_stale()
    with transaction.atomic():
        EmbeddingJob.objects.get_or_create(
            version=version, defaults={"state": EmbeddingJob.DONE}
        )
        job = EmbeddingJob.objects.select_for_update().get(version=version)
        if job.state == EmbeddingJob.RUNNING:
            raise ServiceError(
                "embedding_running",
                "The embeddings of this version are being computed.",
                409,
            )
        job.run += 1
        job.state = EmbeddingJob.RUNNING
        job.done = 0
        job.total = not_embedded(version).count()
        job.heartbeat = timezone.now()
        job.error = ""
        job.save()
        return job.run


def _run(version: RuleVersion, run: int) -> tuple[int, int]:
    """Embed the missing passages step by step, saving the progress of `run`."""
    mine = EmbeddingJob.objects.filter(
        version=version, run=run, state=EmbeddingJob.RUNNING
    )
    computed = reused = 0
    try:
        while todo := not_embedded(version).order_by("pk")[:PROGRESS_BATCH]:
            made, kept = _embed_chunks(todo)
            computed, reused = computed + made, reused + kept
            left = not_embedded(version).count()
            if not mine.update(
                done=F("done") + made + kept,
                total=F("done") + made + kept + left,
                heartbeat=timezone.now(),
            ):
                return computed, reused  # marked stale and started again
    except ServiceError as exc:
        mine.update(state=EmbeddingJob.FAILED, error=exc.code, heartbeat=timezone.now())
        raise
    except Exception:
        mine.update(
            state=EmbeddingJob.FAILED,
            error="embedding_failed",
            heartbeat=timezone.now(),
        )
        raise
    mine.update(state=EmbeddingJob.DONE, heartbeat=timezone.now())
    return computed, reused


def embed_version(version: RuleVersion) -> tuple[int, int]:
    """Give every chunk its embedding: (computed, reused from the same text).

    Idempotent: only the missing ones. Recorded as the version's EmbeddingJob."""
    return _run(version, _claim(version))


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
        if not_embedded(version).exists():
            raise ServiceError(
                "embeddings_missing", "Compute the embeddings of this version first."
            )
        RuleVersion.objects.filter(
            source=version.source, language=version.language, active=True
        ).update(active=False)
        version.active = True
        version.save(update_fields=["active", "updated_at"])


def save_interpretation(
    interpretation: Interpretation, articles: list[RuleArticle]
) -> Interpretation:
    """Save it about these articles, and make it searchable.

    An included point is read within its rule (apps.rules.tree): it stands for
    that rule, as in the article tree the superadmin picks from."""
    with transaction.atomic():
        store_interpretation(interpretation, articles)
    index_interpretation(interpretation)
    return interpretation


def store_interpretation(
    interpretation: Interpretation, articles: list[RuleArticle]
) -> Interpretation:
    """Save it about these articles, without indexing it (`save_interpretation`)."""
    rules = list({a.pk: a for a in (reader(a) for a in articles)}.values())
    if not rules:
        raise ServiceError(
            "interpretation_without_article",
            "An interpretation is about one article at least.",
        )
    if len({a.version_id for a in rules}) > 1:
        raise ServiceError(
            "interpretation_versions_mixed",
            "All the articles of an interpretation must be in the same version.",
        )
    interpretation.version_id = rules[0].version_id
    interpretation.save()
    interpretation.articles.set(rules)
    return interpretation


def index_interpretation(interpretation: Interpretation) -> None:
    """Make an interpretation searchable (call it after each change); a draft
    is not: never found, never read by an answer."""
    if interpretation.status != Interpretation.VALIDATED:
        interpretation.chunks.all().delete()
        return
    articles = interpretation.ordered_articles()
    headings = [f"{a.number} {a.title}".strip() for a in articles]
    chunks = []
    for position, piece in enumerate(split_text(interpretation.text)):
        text = "\n".join([*headings, interpretation.title, piece])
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
            search=SearchVector(
                "text", config=TEXT_CONFIG[interpretation.version.language]
            )
        )
    # After the commit: without its embedding, its words still find it.
    try:
        _embed_chunks(interpretation.chunks.filter(embedding=None))
    except ServiceError as exc:
        LOGGER.warning("Interpretation without embedding: %s", exc.code)


def deactivate(version: RuleVersion) -> None:
    """The assistant no longer answers from this version."""
    RuleVersion.objects.filter(pk=version.pk).update(active=False)


def delete_version(version: RuleVersion) -> None:
    with transaction.atomic():
        RuleSource.objects.select_for_update().get(pk=version.source_id)
        version.refresh_from_db()
        if version.active:
            raise ServiceError("version_active", "Activate another version first.")
        version.delete()
    if version.file:
        version.file.delete(save=False)


def start_embedding(version: RuleVersion) -> None:
    """Compute the missing embeddings on a background thread (no Celery here).

    Refused (`embedding_running`) while a job runs. Interrupted (a deploy), the
    job is shown failed after STALE_AFTER and is simply started again."""
    number = _claim(version)

    def job() -> None:
        try:
            _run(version, number)
        except ServiceError as exc:
            LOGGER.error("Embedding of version %s failed: %s", version.pk, exc.code)

    if not settings.WPIA_JOBS_ASYNC:
        job()
        return

    def run() -> None:
        try:
            job()
        except Exception:
            LOGGER.exception("Embedding of version %s failed", version.pk)
        finally:
            # A thread's connection is never reused by a request: close it.
            connections.close_all()

    threading.Thread(target=run, name="wpia-embed", daemon=True).start()
