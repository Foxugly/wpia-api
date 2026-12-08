"""Cloudflare Turnstile server-side check (fleet convention, from PushIT_server).

Gated on TURNSTILE_SECRET_KEY: with no secret the captcha is off (dev, and
prod until the SSM secret is seeded). With a secret, verification is
fail-closed: an empty token, a timeout or any non-success answer is a refusal.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from django.conf import settings

LOGGER = logging.getLogger("apps.accounts.turnstile")
VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TIMEOUT_SECONDS = 5.0


def turnstile_enabled() -> bool:
    return bool(getattr(settings, "TURNSTILE_SECRET_KEY", ""))


def verify_turnstile_token(token: str, remote_ip: str | None = None) -> bool:
    if not token:
        return False
    secret = getattr(settings, "TURNSTILE_SECRET_KEY", "")
    if not secret:
        return False
    payload = {"secret": secret, "response": token}
    if remote_ip:
        payload["remoteip"] = remote_ip
    try:
        response = httpx.post(VERIFY_URL, data=payload, timeout=TIMEOUT_SECONDS)
        if response.status_code != 200:
            LOGGER.warning("Turnstile siteverify returned %s", response.status_code)
            return False
        return bool(response.json().get("success"))
    except OSError, httpx.HTTPError, ValueError:
        LOGGER.exception("Turnstile siteverify failed; treating as a refusal.")
        return False


def remote_ip(request: Any) -> str | None:
    """nginx is the only proxy: trust the last X-Forwarded-For entry (NUM_PROXIES=1)."""
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[-1].strip()
    return request.META.get("REMOTE_ADDR")
