from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.chat.models import Conversation


class Command(BaseCommand):
    help = "Delete the conversations nobody used for CONVERSATION_DAYS (GDPR)."

    def handle(self, *args: Any, **opts: Any) -> None:
        limit = timezone.now() - timedelta(days=settings.CONVERSATION_DAYS)
        old = Conversation.objects.filter(updated_at__lt=limit)
        count = old.count()
        old.delete()
        self.stdout.write(f"{count} conversation(s) deleted.")
