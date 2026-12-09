"""Superadmin: sources, versions, interpretations, glossary, reported answers."""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import Count, Q, QuerySet
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import generics, serializers, status
from rest_framework.parsers import MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response

from apps.api.access import SuperadminView
from apps.api.errors import ServiceError
from apps.api.views.base import Pages
from apps.api.views.cited import PREFETCH, CitedSerializer
from apps.chat.models import Feedback, Message
from apps.rules.models import (
    LANGUAGES,
    EmbeddingJob,
    Interpretation,
    RuleArticle,
    RuleSource,
    RuleVersion,
)
from apps.rules.services import (
    activate,
    deactivate,
    delete_version,
    import_rules,
    index_interpretation,
    mark_stale,
    not_embedded,
    parse,
    save_interpretation,
    start_embedding,
)
from apps.search.models import GlossaryTerm

MAX_UPLOAD = 30 * 1024 * 1024


class SourceSerializer(serializers.ModelSerializer[RuleSource]):
    class Meta:
        model = RuleSource
        fields = ["id", "name", "slug", "organisation", "priority"]


class SourceListView(SuperadminView, generics.ListCreateAPIView[RuleSource]):
    serializer_class = SourceSerializer
    pagination_class = None
    queryset = RuleSource.objects.all()


class SourceDetailView(SuperadminView, generics.UpdateAPIView[RuleSource]):
    http_method_names = ["patch", "options"]
    serializer_class = SourceSerializer
    queryset = RuleSource.objects.all()


class EmbeddingJobSerializer(serializers.ModelSerializer[EmbeddingJob]):
    """The last embedding job: `done` of `total` passages, `error` if failed."""

    updated_at = serializers.DateTimeField(source="heartbeat", read_only=True)

    class Meta:
        model = EmbeddingJob
        fields = ["state", "done", "total", "updated_at", "error"]
        read_only_fields = fields


class AdminVersionSerializer(serializers.ModelSerializer[RuleVersion]):
    source_name = serializers.CharField(source="source.name", read_only=True)
    articles = serializers.IntegerField(source="article_count", read_only=True)
    #: Passages whose embedding is not computed yet (0 = can be activated).
    missing_embeddings = serializers.SerializerMethodField()
    #: None: never computed through a job.
    embedding = serializers.SerializerMethodField()

    class Meta:
        model = RuleVersion
        fields = [
            "id",
            "source",
            "source_name",
            "edition",
            "language",
            "valid_from",
            "valid_to",
            "file_name",
            "state",
            "active",
            "articles",
            "missing_embeddings",
            "embedding",
            "created_at",
        ]
        read_only_fields = fields

    def get_missing_embeddings(self, version: RuleVersion) -> int:
        return not_embedded(version).count()

    @extend_schema_field(EmbeddingJobSerializer(allow_null=True))
    def get_embedding(self, version: RuleVersion) -> dict[str, Any] | None:
        job = getattr(version, "embedding_job", None)
        return dict(EmbeddingJobSerializer(job).data) if job else None


class VersionUploadSerializer(serializers.Serializer[dict[str, Any]]):
    file = serializers.FileField()
    source = serializers.PrimaryKeyRelatedField(queryset=RuleSource.objects.all())
    edition = serializers.CharField(max_length=60)
    language = serializers.ChoiceField(choices=LANGUAGES)
    valid_from = serializers.DateField(required=False)
    valid_to = serializers.DateField(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        start, end = attrs.get("valid_from"), attrs.get("valid_to")
        if start and end and end < start:
            raise serializers.ValidationError({"valid_to": "Before valid_from."})
        return attrs


class PreviewUploadSerializer(serializers.Serializer[dict[str, Any]]):
    file = serializers.FileField()


class PreviewArticleSerializer(serializers.Serializer[Any]):
    number = serializers.CharField()
    title = serializers.CharField()
    text = serializers.CharField()


class PreviewSerializer(serializers.Serializer[Any]):
    articles = PreviewArticleSerializer(many=True)
    warnings = serializers.ListField(child=serializers.CharField())
    #: Lines that will not be imported.
    preamble = serializers.ListField(child=serializers.CharField())
    dropped = serializers.ListField(child=serializers.CharField())


class VersionPatchSerializer(serializers.Serializer[dict[str, Any]]):
    """Every field optional: the metadata, and/or (de)activation."""

    edition = serializers.CharField(max_length=60, required=False)
    valid_from = serializers.DateField(allow_null=True, required=False)
    valid_to = serializers.DateField(allow_null=True, required=False)
    active = serializers.BooleanField(required=False)


def _edit(version: RuleVersion, data: dict[str, Any]) -> None:
    """Change the edition and validity dates (the file stays as imported)."""
    fields = [f for f in ("edition", "valid_from", "valid_to") if f in data]
    if not fields:
        return
    for field in fields:
        setattr(version, field, data[field])
    start, end = version.valid_from, version.valid_to
    if start and end and end < start:
        raise ServiceError("invalid_dates", "valid_to is before valid_from.")
    same = RuleVersion.objects.filter(
        source=version.source_id, language=version.language, edition=version.edition
    ).exclude(pk=version.pk)
    if same.exists():
        raise ServiceError(
            "version_exists", "This source already has this edition in this language."
        )
    version.save(update_fields=[*fields, "updated_at"])


def _versions() -> QuerySet[RuleVersion]:
    # A job killed by a deploy is shown failed, and can be started again.
    mark_stale()
    return RuleVersion.objects.select_related("source", "embedding_job").annotate(
        article_count=Count("articles")
    )


def _out(pk: int) -> dict[str, Any]:
    return dict(AdminVersionSerializer(_versions().get(pk=pk)).data)


def _read(upload: Any) -> tuple[bytes, str]:
    if (upload.size or 0) > MAX_UPLOAD:
        raise ServiceError("file_too_large", "A rulebook is 30 MB at most.")
    return upload.read(), upload.name or ""


class VersionListView(SuperadminView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="admin_versions_list",
        responses=AdminVersionSerializer(many=True),
    )
    def get(self, request: Request) -> Response:
        return Response(AdminVersionSerializer(_versions(), many=True).data)

    @extend_schema(
        operation_id="admin_versions_import",
        description="Import a rulebook, inactive. Its embeddings follow.",
        request=VersionUploadSerializer,
        responses={201: AdminVersionSerializer},
    )
    def post(self, request: Request) -> Response:
        s = VersionUploadSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        fields = dict(s.validated_data)
        data, name = _read(fields.pop("file"))
        version = import_rules(
            fields.pop("source"), data=data, name=name, with_embeddings=False, **fields
        ).version
        try:
            start_embedding(version)
        except ServiceError as exc:
            # A job already running embeds the new passages too.
            if exc.code != "embedding_running":
                raise
        return Response(_out(version.pk), status=status.HTTP_201_CREATED)


class VersionPreviewView(SuperadminView):
    parser_classes = [MultiPartParser]

    @extend_schema(
        operation_id="admin_versions_preview",
        description="What an import would give. Writes nothing.",
        request=PreviewUploadSerializer,
        responses=PreviewSerializer,
    )
    def post(self, request: Request) -> Response:
        s = PreviewUploadSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        return Response(PreviewSerializer(parse(*_read(s.validated_data["file"]))).data)


class VersionDetailView(SuperadminView):
    @extend_schema(
        operation_id="admin_versions_update",
        request=VersionPatchSerializer,
        responses=AdminVersionSerializer,
    )
    def patch(self, request: Request, pk: int) -> Response:
        s = VersionPatchSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        version = get_object_or_404(RuleVersion, pk=pk)
        with transaction.atomic():  # all or nothing
            _edit(version, data)
            if "active" in data:
                (activate if data["active"] else deactivate)(version)
        return Response(_out(pk))

    @extend_schema(operation_id="admin_versions_delete", responses={204: None})
    def delete(self, request: Request, pk: int) -> Response:
        delete_version(get_object_or_404(RuleVersion, pk=pk))
        return Response(status=status.HTTP_204_NO_CONTENT)


class VersionEmbedView(SuperadminView):
    @extend_schema(
        operation_id="admin_versions_embed",
        description=(
            "Compute the missing embeddings, in the background (idempotent). "
            "409 embedding_running while a job runs; a job silent for 20 minutes "
            "is shown failed (embedding_interrupted) and can be started again."
        ),
        request=None,
        responses={202: AdminVersionSerializer},
    )
    def post(self, request: Request, pk: int) -> Response:
        start_embedding(get_object_or_404(RuleVersion, pk=pk))
        return Response(_out(pk), status=status.HTTP_202_ACCEPTED)


class InterpretationArticleSerializer(serializers.ModelSerializer[RuleArticle]):
    class Meta:
        model = RuleArticle
        fields = ["id", "number", "title"]
        read_only_fields = fields


class InterpretationSerializer(serializers.ModelSerializer[Interpretation]):
    #: The articles it is about, all of one version (an included point stands
    #: for its rule): `interpretation_without_article`,
    #: `interpretation_versions_mixed` otherwise.
    articles = serializers.PrimaryKeyRelatedField(
        many=True, queryset=RuleArticle.objects.all()
    )
    #: Its articles, in the rulebook's order.
    article_links = serializers.SerializerMethodField()
    version_label = serializers.CharField(source="version", read_only=True)

    class Meta:
        model = Interpretation
        fields = [
            "id",
            "articles",
            "article_links",
            "version",
            "version_label",
            "title",
            "text",
            "origin",
            "date",
        ]
        read_only_fields = ["version"]

    @extend_schema_field(InterpretationArticleSerializer(many=True))
    def get_article_links(self, note: Interpretation) -> list[dict[str, Any]]:
        articles = note.ordered_articles()
        return list(InterpretationArticleSerializer(articles, many=True).data)

    def create(self, validated: dict[str, Any]) -> Interpretation:
        articles = validated.pop("articles")
        return save_interpretation(Interpretation(**validated), articles)

    def update(self, note: Interpretation, validated: dict[str, Any]) -> Interpretation:
        articles = validated.pop("articles", None)
        for name, value in validated.items():
            setattr(note, name, value)
        if articles is None:
            note.save()
            index_interpretation(note)
            return note
        return save_interpretation(note, articles)


class InterpretationMixin(SuperadminView):
    serializer_class = InterpretationSerializer
    queryset = Interpretation.objects.select_related(
        "version__source"
    ).prefetch_related("articles")


class InterpretationListView(
    InterpretationMixin, generics.ListCreateAPIView[Interpretation]
):
    pagination_class = Pages


class InterpretationDetailView(
    InterpretationMixin, generics.RetrieveUpdateDestroyAPIView[Interpretation]
):
    http_method_names = ["get", "patch", "delete", "options"]


class GlossarySerializer(serializers.ModelSerializer[GlossaryTerm]):
    class Meta:
        model = GlossaryTerm
        fields = ["id", "term_fr", "synonyms_fr", "terms_en", "active"]

    def validate_term_fr(self, value: str) -> str:
        same = GlossaryTerm.objects.filter(term_fr__iexact=value)
        if self.instance:
            same = same.exclude(pk=self.instance.pk)
        if same.exists():
            raise serializers.ValidationError("This term already exists.", "unique")
        return value


class GlossaryListView(SuperadminView, generics.ListCreateAPIView[GlossaryTerm]):
    serializer_class = GlossarySerializer
    pagination_class = None
    queryset = GlossaryTerm.objects.all()


class GlossaryDetailView(
    SuperadminView, generics.RetrieveUpdateDestroyAPIView[GlossaryTerm]
):
    http_method_names = ["get", "patch", "delete", "options"]
    serializer_class = GlossarySerializer
    queryset = GlossaryTerm.objects.all()


class AdminFeedbackSerializer(serializers.ModelSerializer[Feedback]):
    email = serializers.EmailField(
        source="message.conversation.user.email", read_only=True
    )
    question = serializers.SerializerMethodField()
    answer = serializers.CharField(source="message.text", read_only=True)
    citations = CitedSerializer(source="message.citations", many=True, read_only=True)

    class Meta:
        model = Feedback
        fields = [
            "id",
            "email",
            "question",
            "answer",
            "comment",
            "handled",
            "created_at",
            "citations",
        ]
        read_only_fields = [f for f in fields if f != "handled"]

    def get_question(self, feedback: Feedback) -> str:
        """Only the question reported, never the rest of the conversation."""
        asked = Message.objects.filter(
            Q(pk__lt=feedback.message_id),
            conversation=feedback.message.conversation_id,
            role=Message.USER,
        ).last()
        return asked.text if asked else ""


class FeedbackListView(SuperadminView, generics.ListAPIView[Feedback]):
    serializer_class = AdminFeedbackSerializer
    pagination_class = Pages
    # Not by `handled`: handling a report would move it to another page.
    queryset = (
        Feedback.objects.select_related("message__conversation__user")
        .prefetch_related(f"message__{PREFETCH}")
        .order_by("-created_at", "-pk")
    )


class FeedbackDetailView(SuperadminView, generics.UpdateAPIView[Feedback]):
    http_method_names = ["patch", "options"]
    serializer_class = AdminFeedbackSerializer
    queryset = Feedback.objects.select_related("message__conversation__user")
