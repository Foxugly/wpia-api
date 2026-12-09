"""The streamed Claude call and what it cost.

Errors become `ServiceError`s; the upstream message is only logged."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from typing import Any

import anthropic
from django.conf import settings

from apps.ai.models import AIUsage
from apps.api.errors import ServiceError

LOGGER = logging.getLogger(__name__)

#: Server-side fallback when the model declines (routed by refusal category).
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16_000


def _client() -> Any:
    return anthropic.Anthropic(
        api_key=settings.ANTHROPIC_API_KEY,
        timeout=settings.ANTHROPIC_TIMEOUT_SECONDS,
        max_retries=1,
    )


def _tokens(usage: Any) -> dict[str, int]:
    """Every attempt is billed, a declined one before a fallback included."""
    attempts = getattr(usage, "iterations", None) or [usage]
    names = {
        "input_tokens": "input_tokens",
        "output_tokens": "output_tokens",
        "cache_read_tokens": "cache_read_input_tokens",
        "cache_write_tokens": "cache_creation_input_tokens",
    }
    return {
        ours: sum(getattr(a, theirs, 0) or 0 for a in attempts)
        for ours, theirs in names.items()
    }


def _record(
    user: Any, kind: str, message: Any, outcome: str, asked: Any = None
) -> None:
    AIUsage.objects.create(
        user=user,
        question=asked,
        kind=kind,
        model=getattr(message, "model", "") or "",
        outcome=outcome,
        **_tokens(getattr(message, "usage", None)),
    )


def stream(
    *,
    system: str | list[dict[str, Any]],
    messages: list[dict[str, Any]],
    user: Any,
    kind: str,
    asked: Any = None,
    output_format: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """The SDK's events, as they come. The cost is recorded however it ends, the
    reader leaving included; `asked`: the question (a chat Message) it serves;
    `output_format`: a structured output (`output_config.format`)."""
    if not settings.ANTHROPIC_API_KEY:
        raise ServiceError("ai_not_configured", "ANTHROPIC_API_KEY is not set.", 503)
    outcome = "aborted"
    # The SDK's timeout is between two reads: it does not bound the whole answer.
    deadline = time.monotonic() + settings.ANSWER_MAX_SECONDS
    message: Any = None
    output_config: dict[str, Any] = {"effort": settings.ANTHROPIC_EFFORT}
    if output_format is not None:
        output_config["format"] = output_format
    try:
        with _client().beta.messages.stream(
            model=settings.ANTHROPIC_MODEL,
            max_tokens=MAX_TOKENS,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            output_config=output_config,
            system=system,
            messages=messages,
        ) as events:
            for event in events:
                if event.type == "message_start":
                    message = event.message
                elif event.type == "message_stop":
                    message = event.message
                yield event
                if time.monotonic() > deadline:
                    outcome = "error"
                    LOGGER.warning("Claude call cut: too long")
                    raise ServiceError("ai_unavailable", "The AI is too slow.", 502)
        reason = getattr(message, "stop_reason", None)
        if reason == "refusal":
            outcome = "refused"
            raise ServiceError("ai_refused", "The AI declined this question.", 502)
        outcome = "max_tokens" if reason == "max_tokens" else "ok"
    except anthropic.AuthenticationError as exc:
        outcome = "error"
        LOGGER.error("Claude refused the API key")
        raise ServiceError("ai_not_configured", "Bad API key.", 503) from exc
    except anthropic.APIError as exc:
        outcome = "error"
        LOGGER.warning("Claude call failed: %s", type(exc).__name__)
        raise ServiceError("ai_unavailable", "The AI is unavailable.", 502) from exc
    finally:
        # No message: nothing was answered, nothing is billed.
        if message is not None:
            _record(user, kind, message, outcome, asked)


def structured(
    *,
    system: str | list[dict[str, Any]],
    messages: list[dict[str, Any]],
    user: Any,
    kind: str,
    schema: dict[str, Any],
) -> dict[str, Any]:
    """Claude's answer as the JSON object `schema` describes (structured output),
    streamed like the answers; `ai_bad_output` if it is not one (cut, say)."""
    text = "".join(
        event.text
        for event in stream(
            system=system,
            messages=messages,
            user=user,
            kind=kind,
            output_format={"type": "json_schema", "schema": schema},
        )
        if event.type == "text"
    )
    try:
        out = json.loads(text)
    except ValueError as exc:
        LOGGER.warning("Claude returned no JSON (%s characters)", len(text))
        raise ServiceError(
            "ai_bad_output", "The AI returned no usable JSON.", 502
        ) from exc
    if not isinstance(out, dict):
        raise ServiceError("ai_bad_output", "The AI returned no usable JSON.", 502)
    return out
