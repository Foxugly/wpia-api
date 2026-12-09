from rest_framework.settings import api_settings
from rest_framework.throttling import UserRateThrottle


class _PerUser(UserRateThrottle):
    def get_rate(self) -> str | None:
        # Read at request time (settings overrides apply), not at import.
        return api_settings.DEFAULT_THROTTLE_RATES.get(self.scope)


class AskRateThrottle(_PerUser):
    """A question costs a Claude call."""

    scope = "ask"


class SearchRateThrottle(_PerUser):
    """A search costs an embedding."""

    scope = "search"
