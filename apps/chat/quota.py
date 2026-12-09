"""Questions per day: the account's plan sets the limit, and a global cap guards
the bill.

Only answered questions count: a failed one gives nothing and costs nothing.
Two answers running at once (apps.chat.slots) can pass the limit by one."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import F, Sum
from django.utils import timezone

from apps.accounts.models import Plan
from apps.api.errors import ServiceError
from apps.chat.models import DailyUsage


def _zone() -> ZoneInfo:
    return ZoneInfo(settings.QUOTA_TIME_ZONE)


def today() -> date:
    return timezone.localdate(timezone=_zone())


def resets_at() -> datetime:
    """The next midnight, where the day is counted."""
    return datetime.combine(today() + timedelta(days=1), time(), tzinfo=_zone())


def plan_of(user: Any) -> Plan | None:
    """The plan in force: the account's own until its end date, else the default."""
    if user.plan_id and (user.plan_until is None or user.plan_until >= today()):
        return user.plan
    return Plan.objects.filter(is_default=True).first()


def limit_of(user: Any) -> int | None:
    """Questions a day; None = unlimited."""
    if user.is_superuser:
        return None
    plan = plan_of(user)
    # No default plan at all: closed rather than open.
    return 0 if plan is None else plan.daily_questions


def used(user: Any) -> int:
    row = DailyUsage.objects.filter(user=user, day=today()).first()
    return row.questions if row else 0


def status(user: Any) -> dict[str, Any]:
    plan, limit, count = plan_of(user), limit_of(user), used(user)
    return {
        "plan": None if user.is_superuser or plan is None else plan.name,
        "limit": limit,
        "used": count,
        "remaining": None if limit is None else max(limit - count, 0),
        "resets_at": resets_at(),
    }


def check(user: Any) -> None:
    """Before a question: refused when the account, or the site, is at its limit."""
    limit = limit_of(user)
    if limit is not None and used(user) >= limit:
        raise ServiceError(
            "quota_exceeded", "No questions left today for this account.", 429
        )
    cap = settings.ASK_DAILY_GLOBAL
    if cap and not user.is_superuser:
        total = DailyUsage.objects.filter(day=today()).aggregate(n=Sum("questions"))
        if (total["n"] or 0) >= cap:
            raise ServiceError(
                "service_busy", "The assistant is at its limit for today.", 429
            )


def count(user: Any) -> None:
    """One more answered question; call it inside the transaction that saves it."""
    row, _ = DailyUsage.objects.get_or_create(user=user, day=today())
    DailyUsage.objects.filter(pk=row.pk).update(questions=F("questions") + 1)
