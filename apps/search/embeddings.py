"""Embeddings from Voyage AI: `document` for the corpus, `query` for questions."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import httpx
from django.conf import settings

from apps.ai.models import AIUsage
from apps.api.errors import ServiceError
from apps.search.models import EMBEDDING_DIMENSIONS

LOGGER = logging.getLogger(__name__)

URL = "https://api.voyageai.com/v1/embeddings"
BATCH = 64
BATCH_CHARS = 120_000


def _batches(texts: list[str]) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 0
    for text in texts:
        if batch and (len(batch) == BATCH or size + len(text) > BATCH_CHARS):
            yield batch
            batch, size = [], 0
        batch.append(text)
        size += len(text)
    if batch:
        yield batch


def _unavailable() -> ServiceError:
    return ServiceError("ai_unavailable", "The embedding service is unavailable.", 502)


def embed(
    texts: list[str], input_type: str, user: Any = None, asked: Any = None
) -> list[list[float]]:
    """One vector per text, in order; `asked`: the question it serves, if any."""
    if not settings.VOYAGE_API_KEY:
        raise ServiceError("ai_not_configured", "VOYAGE_API_KEY is not set.", 503)
    vectors: list[list[float]] = []
    for batch in _batches(texts):
        try:
            response = httpx.post(
                URL,
                headers={"Authorization": f"Bearer {settings.VOYAGE_API_KEY}"},
                json={
                    "input": batch,
                    "model": settings.VOYAGE_MODEL,
                    "input_type": input_type,
                    "output_dimension": EMBEDDING_DIMENSIONS,
                },
                timeout=30,
            )
            response.raise_for_status()
            body = response.json()
            rows = sorted(body["data"], key=lambda row: row["index"])
            got = [row["embedding"] for row in rows]
        except httpx.HTTPStatusError as exc:
            # The status only: the body may echo the texts.
            LOGGER.error("Voyage answered %s", exc.response.status_code)
            raise _unavailable() from None
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            LOGGER.error("Voyage call failed: %s", type(exc).__name__)
            raise _unavailable() from None
        if len(got) != len(batch) or any(len(v) != EMBEDDING_DIMENSIONS for v in got):
            raise _unavailable()
        AIUsage.objects.create(
            user=user,
            question=asked,
            kind=f"embed_{input_type}",
            model=settings.VOYAGE_MODEL,
            input_tokens=(body.get("usage") or {}).get("total_tokens", 0),
            outcome="ok",
        )
        vectors += got
    return vectors
