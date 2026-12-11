"""The daily spend alert.

Each billed call (`AIUsage.save`) checks today's total cost (UTC day, the same
prices as the Costs page): once it crosses `AI_DAILY_ALERT_USD`, the superadmins
get one mail that day (on the mail thread), and a warning is logged and sent to
Sentry. One aggregate query per call until then; afterwards a cache flag skips
even that. The `SpendAlert` row of the day (unique) makes it once per day, even
with two workers crossing it together."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import sentry_sdk
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.mail import send_mail
from django.db.models import Sum
from django.template import Context
from django.template.loader import get_template
from django.utils import timezone, translation
from django.utils.formats import date_format

from apps.accounts.emails import _dispatch, _lang

LOGGER = logging.getLogger(__name__)
TOP = 3


def _key(day: date) -> str:
    return f"wpia:spend-alert:{day.isoformat()}"


def _today() -> tuple[date, datetime, datetime]:
    day = timezone.now().astimezone(UTC).date()
    start = datetime.combine(day, time.min, tzinfo=UTC)
    return day, start, start + timedelta(days=1)


def check() -> None:
    """Never raises: an alert must not break the billing of a call."""
    try:
        _check()
    except Exception:  # noqa: BLE001 - logged (and sent to Sentry)
        LOGGER.exception("Spend alert failed")


def _check() -> None:
    from apps.ai.models import AIUsage, SpendAlert

    threshold = Decimal(settings.AI_DAILY_ALERT_USD)
    if threshold <= 0:
        return
    day, start, end = _today()
    if cache.get(_key(day)):
        return
    calls = AIUsage.objects.filter(at__gte=start, at__lt=end)
    total = calls.aggregate(total=Sum("cost"))["total"] or Decimal(0)
    if total < threshold:
        return
    _, created = SpendAlert.objects.get_or_create(day=day, defaults={"total": total})
    cache.set(_key(day), True, 2 * 24 * 3600)
    if not created:
        return
    top = list(
        calls.values("user__email")
        .annotate(cost=Sum("cost"))
        .order_by("-cost", "user__email")[:TOP]
    )
    message = f"AI spend today {total:.2f} USD crossed {threshold:.2f} USD"
    LOGGER.warning(message)
    if sentry_sdk.is_initialized():
        sentry_sdk.capture_message(message, level="warning")
    _notify(day, total, threshold, top)


def _notify(
    day: date, total: Decimal, threshold: Decimal, top: list[dict[str, Any]]
) -> None:
    link = f"{settings.FRONTEND_URL}/admin/costs"
    accounts = [
        {"email": row["user__email"] or "—", "cost": f"{row['cost'] or 0:.2f}"}
        for row in top
    ]
    admins = get_user_model().objects.filter(is_superuser=True, is_active=True)
    for admin in admins:
        context = {
            "day": day,
            "total": f"{total:.2f}",
            "threshold": f"{threshold:.2f}",
            "accounts": accounts,
            "link": link,
        }
        lang, email = _lang(admin), admin.email
        _dispatch(lambda c=context, la=lang, e=email: _send(c, la, e))


def _send(context: dict[str, Any], lang: str, email: str) -> None:
    # The day as the admin's language writes it (« 1 mai 2030 », « May 1, 2030 »).
    with translation.override(lang):
        context = {**context, "day": date_format(context["day"], "DATE_FORMAT")}
    text = get_template(f"ai/email/spend.{lang}.txt").template.render(
        Context(context, autoescape=False)
    )
    subject, _, body = text.partition("\n")
    send_mail(subject.strip(), body.lstrip("\r\n"), None, [email])
