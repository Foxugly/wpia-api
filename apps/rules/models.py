"""The official texts: source > edition (version) > article, and interpretations."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

LANGUAGES = [("en", "English"), ("fr", "Français"), ("nl", "Nederlands")]


class RuleSource(models.Model):
    """Who publishes the rules (World Aquatics, the Belgian federation…)."""

    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=60, unique=True)
    organisation = models.CharField(max_length=120, blank=True)
    #: Lower comes first when several sources answer the same question.
    priority = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ["priority", "name"]

    def __str__(self) -> str:
        return self.name


class RuleVersion(models.Model):
    IMPORTING = "importing"
    READY = "ready"
    FAILED = "failed"
    STATES = [(IMPORTING, "importing"), (READY, "ready"), (FAILED, "failed")]

    source = models.ForeignKey(
        RuleSource, on_delete=models.PROTECT, related_name="versions"
    )
    edition = models.CharField(max_length=60)
    language = models.CharField(max_length=2, choices=LANGUAGES)
    valid_from = models.DateField(null=True, blank=True)
    valid_to = models.DateField(null=True, blank=True)
    #: The imported file (private, never served).
    file = models.FileField(upload_to="rules/", blank=True)
    file_name = models.CharField(max_length=255, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    state = models.CharField(max_length=10, choices=STATES, default=IMPORTING)
    error = models.CharField(max_length=500, blank=True)
    #: Only active versions are searched. An import stays inactive until reviewed.
    active = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["source", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["source", "language", "edition"], name="version_unique"
            ),
            models.UniqueConstraint(
                fields=["source", "language"],
                condition=Q(active=True),
                name="version_one_active",
            ),
            models.CheckConstraint(
                condition=Q(active=False) | Q(state="ready"),
                name="version_active_is_ready",
            ),
            models.CheckConstraint(
                condition=Q(valid_to__isnull=True)
                | Q(valid_from__isnull=True)
                | Q(valid_to__gte=models.F("valid_from")),
                name="version_dates_in_order",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.source} {self.edition} ({self.language})"


class RuleArticle(models.Model):
    """One numbered article, with the exact official text."""

    version = models.ForeignKey(
        RuleVersion, on_delete=models.CASCADE, related_name="articles"
    )
    #: As printed (« 21.3 », « WP 21.3 »).
    number = models.CharField(max_length=40)
    title = models.CharField(max_length=300, blank=True)
    section = models.CharField(max_length=300, blank=True)
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="children",
    )
    #: Order in the document.
    position = models.PositiveIntegerField()
    text = models.TextField()
    #: Read, searched and cited as part of its parent (2.2.2.1 within 2.2.2).
    included = models.BooleanField(default=False)

    class Meta:
        ordering = ["version", "position"]
        constraints = [
            models.UniqueConstraint(
                fields=["version", "number"], name="article_number_unique"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.number} {self.title}".strip()


class Interpretation(models.Model):
    """An official interpretation or a worked case about one or several articles,
    all of the same version (`apps.rules.services.save_interpretation`)."""

    DRAFT = "draft"
    VALIDATED = "validated"
    STATUSES = [(DRAFT, "draft"), (VALIDATED, "validated")]
    ADMIN = "admin"
    CLAUDE = "claude"
    AUTHORS = [(ADMIN, "admin"), (CLAUDE, "claude")]

    #: The version of all its articles: deleted with it.
    version = models.ForeignKey(
        RuleVersion, on_delete=models.CASCADE, related_name="interpretations"
    )
    #: Rules, never an included point (it stands for its rule).
    articles = models.ManyToManyField(RuleArticle, related_name="interpretations")
    title = models.CharField(max_length=200)
    text = models.TextField()
    origin = models.CharField(max_length=200, blank=True)
    date = models.DateField(null=True, blank=True)
    #: Its copy on the edition that replaced its version (apps.rules.carry). The
    #: copy deleted, it is to carry over again.
    carried_to = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="carried_from",
    )
    #: Its edition replaced, the superadmin chose not to carry it over.
    archived_at = models.DateTimeField(null=True, blank=True)
    #: Only a validated one is searched and read by the answers; a draft is
    #: Claude's proposal (apps.rules.drafts), until the superadmin validates it.
    status = models.CharField(max_length=10, choices=STATUSES, default=VALIDATED)
    author = models.CharField(max_length=10, choices=AUTHORS, default=ADMIN)
    #: The answer it was drafted from: handled (its report too) once validated.
    source_message = models.ForeignKey(
        "chat.Message",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    #: Its translations: the interpretations of a group say the same thing in the
    #: other languages of its source and edition (apps.rules.translate); none: alone.
    group = models.UUIDField(null=True, blank=True, db_index=True)
    #: The one of its group it was translated from (Claude's proposal).
    translated_from = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="translations",
    )
    #: Validated, then the one it was translated from changed: to review.
    translation_stale = models.BooleanField(default=False)

    class Meta:
        ordering = ["version", "-date", "pk"]

    def __str__(self) -> str:
        return self.title

    def ordered_articles(self) -> list[RuleArticle]:
        """Its articles in the rulebook's order (from the prefetch cache if any)."""
        return sorted(self.articles.all(), key=lambda a: (a.position, a.pk))

    @property
    def first_article(self) -> RuleArticle | None:
        """The one it is shown under when one is needed (a citation's link)."""
        return next(iter(self.ordered_articles()), None)


class InterpretationRevision(models.Model):
    """One change of an interpretation, as it was after it: append-only
    (`apps.rules.history`), deleted with its interpretation."""

    CREATE = "create"
    EDIT = "edit"
    VALIDATE = "validate"
    CARRY = "carry"
    ARCHIVE = "archive"
    TRANSLATE = "translate"
    ACTIONS = [
        (CREATE, "create"),
        (EDIT, "edit"),
        (VALIDATE, "validate"),
        (CARRY, "carry"),
        (ARCHIVE, "archive"),
        (TRANSLATE, "translate"),
    ]

    interpretation = models.ForeignKey(
        Interpretation, on_delete=models.CASCADE, related_name="revisions"
    )
    at = models.DateTimeField(auto_now_add=True)
    #: Who did it; none for the first revision of an existing one, or an account
    #: deleted since.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    action = models.CharField(max_length=10, choices=ACTIONS)
    title = models.CharField(max_length=200)
    text = models.TextField()
    origin = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=10)
    version_label = models.CharField(max_length=300)
    #: Its articles then: [{"id", "number"}], in the rulebook's order.
    articles = models.JSONField(default=list)

    class Meta:
        ordering = ["-at", "-pk"]

    def __str__(self) -> str:
        return f"{self.interpretation_id} {self.action}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValueError("An interpretation revision is never changed.")
        super().save(*args, **kwargs)


class EmbeddingJob(models.Model):
    """The last computation of a version's embeddings, on a background thread.

    A deploy kills the thread silently: a job whose heartbeat is older than
    `services.STALE_AFTER` is marked failed, and can be started again."""

    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    STATES = [(RUNNING, "running"), (DONE, "done"), (FAILED, "failed")]

    version = models.OneToOneField(
        RuleVersion, on_delete=models.CASCADE, related_name="embedding_job"
    )
    state = models.CharField(max_length=10, choices=STATES, default=RUNNING)
    #: Bumped at each start: an older thread still alive stops at its next step.
    run = models.PositiveIntegerField(default=0)
    #: Passages embedded by this run / to embed in all (done + still missing).
    done = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    #: Last progress (or start, or end).
    heartbeat = models.DateTimeField(default=timezone.now)
    #: Error code of a failed job (`ai_unavailable`, `embedding_interrupted`…).
    error = models.CharField(max_length=60, blank=True)

    def __str__(self) -> str:
        return f"{self.version}: {self.state}"
