"""What a call cost, in USD, at the list prices of `settings.AI_PRICES`."""

from __future__ import annotations

from decimal import Decimal

from django.conf import settings

MILLION = Decimal(1_000_000)


def _prices(model: str) -> tuple[Decimal, ...] | None:
    # « claude-opus-5-5-20261201 » is priced as « claude-opus-5-5 ».
    for name, prices in sorted(settings.AI_PRICES.items(), key=lambda p: -len(p[0])):
        if model == name or model.startswith(f"{name}-"):
            return tuple(Decimal(str(p)) for p in prices)
    return None


def cost(
    model: str, input_tokens: int, output_tokens: int, cache_read: int, cache_write: int
) -> Decimal | None:
    """None when the model has no known price."""
    prices = _prices(model)
    if prices is None:
        return None
    tokens = (input_tokens, output_tokens, cache_read, cache_write)
    return (
        sum((Decimal(n) * p for n, p in zip(tokens, prices, strict=True)), Decimal(0))
        / MILLION
    )
