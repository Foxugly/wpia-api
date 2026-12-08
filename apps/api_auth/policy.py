"""Who must pass the TOTP second factor (spec §6)."""

from __future__ import annotations

from typing import Any

#: JWT claim set to true only on tokens minted after the TOTP step.
MFA_CLAIM = "mfa"


def mfa_required(user: Any) -> bool:
    """The superadmin only (administration); invited readers sign in directly."""
    return bool(user.is_superuser)


def token_has_mfa(request: Any) -> bool:
    """True when the request's JWT was minted after the second factor."""
    auth = getattr(request, "auth", None)
    try:
        return bool(auth is not None and auth.get(MFA_CLAIM) is True)
    except AttributeError:
        return False
