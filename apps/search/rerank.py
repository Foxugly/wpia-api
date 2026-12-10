"""Reranking by Voyage AI: a model reads the question with each passage and says
how well the passage answers it (finer than comparing two embeddings)."""

from __future__ import annotations

import logging
from typing import Any

import httpx
from django.conf import settings

from apps.ai.models import AIUsage
from apps.api.errors import ServiceError

LOGGER = logging.getLogger(__name__)

URL = "https://api.voyageai.com/v1/rerank"


def _unavailable() -> ServiceError:
    return ServiceError("ai_unavailable", "The rerank service is unavailable.", 502)


def rerank(
    query: str, documents: list[str], user: Any = None, asked: Any = None
) -> list[int]:
    """The indexes of `documents`, the best answer to `query` first."""
    if not settings.VOYAGE_API_KEY:
        raise ServiceError("ai_not_configured", "VOYAGE_API_KEY is not set.", 503)
    try:
        response = httpx.post(
            URL,
            headers={"Authorization": f"Bearer {settings.VOYAGE_API_KEY}"},
            json={
                "query": query,
                "documents": documents,
                "model": settings.VOYAGE_RERANK_MODEL,
                "truncation": True,
            },
            timeout=30,
        )
        response.raise_for_status()
        body = response.json()
        rows = sorted(body["data"], key=lambda row: -row["relevance_score"])
        order = [row["index"] for row in rows]
    except httpx.HTTPStatusError as exc:
        # The status only: the body may echo the texts.
        LOGGER.error("Voyage rerank answered %s", exc.response.status_code)
        raise _unavailable() from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        LOGGER.error("Voyage rerank failed: %s", type(exc).__name__)
        raise _unavailable() from None
    if sorted(order) != list(range(len(documents))):
        raise _unavailable()
    AIUsage.objects.create(
        user=user,
        question=asked,
        kind="rerank",
        model=settings.VOYAGE_RERANK_MODEL,
        input_tokens=(body.get("usage") or {}).get("total_tokens", 0),
        outcome="ok",
    )
    return order
