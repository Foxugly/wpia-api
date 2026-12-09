"""How many answers one user may have running: each holds a server thread."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core.cache import cache

from apps.api.errors import ServiceError

MAX_ASKS = 2


def take(user: Any) -> str:
    """A slot, to give back with `release`."""
    # Forgotten (the server was killed), a slot comes back by itself.
    ttl = settings.ANSWER_MAX_SECONDS + 2 * settings.ANTHROPIC_TIMEOUT_SECONDS
    for n in range(MAX_ASKS):
        key = f"ask-slot:{user.pk}:{n}"
        if cache.add(key, 1, ttl):
            return key
    raise ServiceError("too_many_asks", "Wait for the running answers.", 429)


def release(key: str) -> None:
    cache.delete(key)
