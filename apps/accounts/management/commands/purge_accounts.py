from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = (
        "Delete the accounts whose address was never confirmed after "
        "UNCONFIRMED_DAYS (registrations and invitations never accepted)."
    )

    def handle(self, *args: Any, **opts: Any) -> None:
        limit = timezone.now() - timedelta(days=settings.UNCONFIRMED_DAYS)
        old = get_user_model().objects.filter(
            email_confirmed=False,
            is_superuser=False,
            is_staff=False,
            date_joined__lt=limit,
        )
        count = old.count()
        old.delete()
        self.stdout.write(f"{count} unconfirmed account(s) deleted.")
