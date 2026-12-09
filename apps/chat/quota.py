"""Questions per day: the account's plan sets the limit, and a global cap on the
free (default plan) accounts guards the bill.

A question is taken before Claude is called and given back only when the server
fails: a reader who leaves before the end has had the answer and pays for it."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connection, transaction
from django.db.models import F, Sum
from django.utils import timezone

from apps.accounts.models import Plan
from apps.api.errors import ServiceError
from apps.chat.models import DailyUsage

#: pg_advisory_xact_lock key of the global cap (any constant unique to WPIA).
GLOBAL_LOCK = 0x57504941  # "WPIA"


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


def take(user: Any) -> date:
    """Before a question: one more, or refused when the account (or the free
    accounts together) are at their limit. Returns the day to `give_back` to."""
    day, limit = today(), limit_of(user)
    plan = None if user.is_superuser else plan_of(user)
    free = plan is not None and plan.is_default
    with transaction.atomic():
        DailyUsage.objects.get_or_create(user=user, day=day)
        # Locked: two answers at once cannot both take the last question.
        row = DailyUsage.objects.select_for_update().get(user=user, day=day)
        if limit is not None and row.questions >= limit:
            raise ServiceError(
                "quota_exceeded", "No questions left today for this account.", 429
            )
        cap = settings.ASK_DAILY_GLOBAL
        if free and cap:
            # One free question at a time is checked against the cap (held until
            # the commit): concurrent ones cannot all slip under it.
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [GLOBAL_LOCK])
            total = DailyUsage.objects.filter(day=day, free=True).aggregate(
                n=Sum("questions")
            )
            if (total["n"] or 0) >= cap:
                raise ServiceError(
                    "service_busy", "The assistant is at its limit for today.", 429
                )
        row.questions = F("questions") + 1
        # Once counted as free, the day stays counted toward the cap.
        row.free = row.free or free
        row.save(update_fields=["questions", "free"])
    return day


def give_back(user: Any, day: date) -> None:
    """The server failed to answer: the question was not used."""
    DailyUsage.objects.filter(user=user, day=day, questions__gt=0).update(
        questions=F("questions") - 1
    )
