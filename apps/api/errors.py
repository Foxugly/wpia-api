from __future__ import annotations


class ServiceError(Exception):
    """A refused write: `code` is the stable API error code (spec §4bis)."""

    def __init__(self, code: str, detail: str, status: int = 400) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status


def forbidden(detail: str = "You are not allowed to do this.") -> ServiceError:
    return ServiceError("forbidden", detail, 403)
