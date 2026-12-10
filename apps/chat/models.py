"""Conversations (private to their user), the articles cited, and feedback."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q


class Conversation(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="conversations"
    )
    title = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return self.title or f"conversation {self.pk}"


class Message(models.Model):
    USER = "user"
    ASSISTANT = "assistant"
    ROLES = [(USER, "user"), (ASSISTANT, "assistant")]

    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="messages"
    )
    role = models.CharField(max_length=10, choices=ROLES)
    text = models.TextField()
    #: Answers only: False = « not covered by the rules provided », or no citation.
    covered = models.BooleanField(null=True, blank=True)
    #: Answers to a first question: the question and the rules it was answered
    #: from (apps.chat.answer.reuse_key). The same key may get this answer again.
    reuse_key = models.CharField(max_length=64, blank=True, db_index=True)
    #: A copy of an earlier answer: Claude was not asked.
    reused = models.BooleanField(default=False)
    #: Answers only: the superadmin dealt with it in « Questions à traiter ».
    handled = models.BooleanField(default=False)
    #: Answers only: article numbers it names that were not among the texts it
    #: was given (apps.chat.citecheck); listed in « Questions à traiter ».
    unread_citations = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(role="assistant") | Q(covered__isnull=True),
                name="message_covered_is_for_answers",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.role} {self.pk}"


class MessageCitation(models.Model):
    """An article (or interpretation) an answer relies on.

    `label` and `quote` are copies: the history stays readable after the version
    is deleted."""

    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name="citations"
    )
    article = models.ForeignKey(
        "rules.RuleArticle", null=True, on_delete=models.SET_NULL, related_name="+"
    )
    interpretation = models.ForeignKey(
        "rules.Interpretation", null=True, on_delete=models.SET_NULL, related_name="+"
    )
    position = models.PositiveSmallIntegerField()
    label = models.CharField(max_length=400)
    quote = models.TextField(blank=True)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(
                fields=["message", "position"], name="citation_position_unique"
            ),
            models.CheckConstraint(
                condition=Q(article__isnull=True) | Q(interpretation__isnull=True),
                name="citation_one_target",
            ),
        ]

    def __str__(self) -> str:
        return self.label


class Feedback(models.Model):
    """« Réponse incorrecte », at most one per answer."""

    message = models.OneToOneField(
        Message, on_delete=models.CASCADE, related_name="feedback"
    )
    comment = models.TextField(blank=True, max_length=2000)
    handled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["handled", "-created_at"]

    def __str__(self) -> str:
        return f"feedback {self.pk}"


class DailyUsage(models.Model):
    """Questions answered per account and per day (Europe/Brussels): the quota.

    Not counted from the messages, which their owner can delete."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    day = models.DateField()
    questions = models.PositiveIntegerField(default=0)
    #: Counted under the default plan: only these count toward ASK_DAILY_GLOBAL.
    free = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "day"], name="usage_user_day"),
        ]
        indexes = [models.Index(fields=["day"])]

    def __str__(self) -> str:
        return f"{self.user_id} {self.day}: {self.questions}"
