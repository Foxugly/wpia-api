from typing import Any

from django.conf import settings
from django.db import models

from apps.ai.pricing import cost


class AIUsage(models.Model):
    """One billed call (Claude or Voyage). Kept, anonymous, when the user leaves."""

    at = models.DateTimeField(auto_now_add=True, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    kind = models.CharField(max_length=30)
    model = models.CharField(max_length=80, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_read_tokens = models.PositiveIntegerField(default=0)
    cache_write_tokens = models.PositiveIntegerField(default=0)
    outcome = models.CharField(max_length=20)
    #: The question this call answered or searched for, if any.
    question = models.ForeignKey(
        "chat.Message",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="usage",
    )
    #: USD at the list prices of the day (settings.AI_PRICES); empty if unknown.
    cost = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)

    class Meta:
        ordering = ["-at"]

    def __str__(self) -> str:
        return f"{self.kind} {self.outcome}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        asked = (
            self.question
            if self.question_id or "question" in self._state.fields_cache
            else None
        )
        if asked is not None and (
            asked.pk is None or not type(asked).objects.filter(pk=asked.pk).exists()
        ):
            # A reader who left: the question is gone, the call is still billed.
            self.question = None
        if self.cost is None:
            self.cost = cost(
                self.model,
                self.input_tokens,
                self.output_tokens,
                self.cache_read_tokens,
                self.cache_write_tokens,
            )
        adding = self._state.adding
        super().save(*args, **kwargs)
        if adding and self.cost:
            from apps.ai import alerts

            alerts.check()


class SpendAlert(models.Model):
    """The day (UTC) today's AI cost crossed AI_DAILY_ALERT_USD and the
    superadmins were told: one per day (apps.ai.alerts)."""

    day = models.DateField(unique=True)
    #: Today's cost when it was crossed, in USD.
    total = models.DecimalField(max_digits=12, decimal_places=8)
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-day"]

    def __str__(self) -> str:
        return f"{self.day}: {self.total}"
