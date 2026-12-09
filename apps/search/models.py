"""What the search reads: chunks of official text, and the FR > EN glossary."""

from __future__ import annotations

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from pgvector.django import VectorField

#: Voyage `voyage-4-large` default. Changing it means a migration + re-embedding.
EMBEDDING_DIMENSIONS = 1024
#: PostgreSQL text search configuration of each rule language.
TEXT_CONFIG = {"en": "english", "fr": "french", "nl": "dutch"}


class Chunk(models.Model):
    """A searchable passage of exactly one article or one interpretation."""

    article = models.ForeignKey(
        "rules.RuleArticle",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="chunks",
    )
    interpretation = models.ForeignKey(
        "rules.Interpretation",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="chunks",
    )
    position = models.PositiveSmallIntegerField(default=0)
    text = models.TextField()
    #: SHA-256 of what was embedded: the same text reuses its embedding.
    text_hash = models.CharField(max_length=64, db_index=True)
    #: Model that made the embedding (vectors of two models do not compare).
    embedding_model = models.CharField(max_length=60, blank=True)
    #: No vector index: exact search is fast enough for a few thousand chunks.
    embedding = VectorField(dimensions=EMBEDDING_DIMENSIONS, null=True, blank=True)
    search = SearchVectorField(null=True, editable=False)

    class Meta:
        ordering = ["pk"]
        indexes = [GinIndex(fields=["search"], name="chunk_search_gin")]
        constraints = [
            models.CheckConstraint(
                condition=Q(article__isnull=False, interpretation__isnull=True)
                | Q(article__isnull=True, interpretation__isnull=False),
                name="chunk_one_owner",
            ),
            models.UniqueConstraint(
                fields=["article", "position"], name="chunk_article_position"
            ),
            models.UniqueConstraint(
                fields=["interpretation", "position"],
                name="chunk_interpretation_position",
            ),
        ]

    def __str__(self) -> str:
        return f"chunk {self.pk}"


class GlossaryTerm(models.Model):
    """A French term and the English ones it stands for in the rules."""

    term_fr = models.CharField(max_length=80)
    synonyms_fr = ArrayField(models.CharField(max_length=80), default=list, blank=True)
    terms_en = ArrayField(models.CharField(max_length=80))
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["term_fr"]
        constraints = [
            models.UniqueConstraint(Lower("term_fr"), name="glossary_term_unique"),
        ]

    def __str__(self) -> str:
        return self.term_fr


class EvalCase(models.Model):
    """A question of the search regression set added from the administration
    (« Ajouter au jeu de test »): `run_eval --from-db` reads them with the file."""

    question = models.TextField()
    #: As in eval/questions.yaml: fr, nl, en…; empty: unknown.
    language = models.CharField(max_length=2, blank=True)
    #: Source slug (or « * »: any) > the article numbers a good answer needs; {}:
    #: out of scope.
    articles = models.JSONField(default=dict, blank=True)
    #: The answer it was added from, if any.
    message = models.ForeignKey(
        "chat.Message",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return self.question[:60]
