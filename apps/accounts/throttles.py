from rest_framework.settings import api_settings
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle


class EmailRateThrottle(AnonRateThrottle):
    """Endpoints that send a mail or check a mailed key."""

    scope = "email"


class DeleteRateThrottle(UserRateThrottle):
    """Password-checked endpoint: bounded per account (no password guessing)."""

    scope = "delete_account"

    def get_rate(self) -> str | None:
        # Read at request time (settings overrides apply), not at import.
        return api_settings.DEFAULT_THROTTLE_RATES.get(self.scope)
