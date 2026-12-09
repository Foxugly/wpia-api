"""Superadmin: sources, versions, interpretations, glossary, reported answers."""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import Count, Q, QuerySet
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from rest_framework import generics, serializers, status
from rest_framework.parsers import MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response

from apps.api.access import SuperadminView
from apps.api.errors import ServiceError
from apps.api.views.base import Pages
from apps.api.views.cited import PREFETCH, CitedSerializer
from apps.chat.models import Feedback, Message
from apps.rules import carry, drafts, history, translate
from apps.rules.models import (
    LANGUAGES,
    EmbeddingJob,
    Interpretation,
    InterpretationRevision,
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


class TranslationMemberSerializer(serializers.ModelSerializer[Interpretation]):
    """One interpretation of a group of translations."""

    language = serializers.CharField(source="version.language", read_only=True)

    class Meta:
        model = Interpretation
        fields = ["id", "language", "status", "translation_stale"]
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
    #: `to_carry`: its edition was replaced (another one of its source and
    #: language is active); `carried` (to `carried_to`) or `archived` once done.
    state = serializers.SerializerMethodField()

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
            "state",
            "carried_to",
            "status",
            "author",
            "source_message",
            "group",
            "translated_from",
            "translation_stale",
            "translations",
        ]
        #: `status`: a `draft` (Claude's proposal) is neither searched nor read
        #: by the answers until validated (`.../validate/`).
        read_only_fields = [
            "version",
            "carried_to",
            "status",
            "author",
            "source_message",
            "group",
            "translated_from",
            "translation_stale",
        ]

    #: Its group of translations (itself included), by language; empty: alone.
    translations = serializers.SerializerMethodField()

    @extend_schema_field(TranslationMemberSerializer(many=True))
    def get_translations(self, note: Interpretation) -> list[dict[str, Any]]:
        if note.group is None:
            return []
        members = translate.group_of(note).select_related("version")
        members = sorted(members, key=lambda n: (n.version.language, n.pk))
        return list(TranslationMemberSerializer(members, many=True).data)

    @extend_schema_field(serializers.ChoiceField(choices=carry.STATES))
    def get_state(self, note: Interpretation) -> str:
        return carry.state(note)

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


def _notes() -> QuerySet[Interpretation]:
    return carry.with_replaced(
        Interpretation.objects.select_related(
            "version__source", "carried_to"
        ).prefetch_related("articles")
    )


class InterpretationMixin(SuperadminView):
    serializer_class = InterpretationSerializer

    def get_queryset(self) -> QuerySet[Interpretation]:
        return _notes()


@extend_schema(
    parameters=[
        OpenApiParameter(
            "state",
            OpenApiTypes.STR,
            enum=[carry.TO_CARRY],
            description="to_carry: those of a replaced edition, not yet done",
        ),
        OpenApiParameter(
            "status",
            OpenApiTypes.STR,
            enum=[Interpretation.DRAFT, Interpretation.VALIDATED],
        ),
        OpenApiParameter(
            "translation",
            OpenApiTypes.STR,
            enum=["stale"],
            description="stale: translations to review (their source changed)",
        ),
    ]
)
class InterpretationListView(
    InterpretationMixin, generics.ListCreateAPIView[Interpretation]
):
    pagination_class = Pages

    def perform_create(self, serializer: Any) -> None:
        note = serializer.save()
        history.record(note, InterpretationRevision.CREATE, self.request.user)

    def get_queryset(self) -> QuerySet[Interpretation]:
        out = _notes()
        state = self.request.query_params.get("state")
        if state == carry.TO_CARRY:
            out = carry.to_carry(out)
        elif state:
            raise ServiceError("invalid_filter", "state: to_carry.")
        status_ = self.request.query_params.get("status")
        if status_ in (Interpretation.DRAFT, Interpretation.VALIDATED):
            out = out.filter(status=status_)
        elif status_:
            raise ServiceError("invalid_filter", "status: draft or validated.")
        translation = self.request.query_params.get("translation")
        if translation == "stale":
            out = out.filter(translation_stale=True, status=Interpretation.VALIDATED)
        elif translation:
            raise ServiceError("invalid_filter", "translation: stale.")
        return out


class InterpretationSummarySerializer(serializers.Serializer[Any]):
    #: Interpretations of a replaced edition, neither carried over nor archived.
    to_carry = serializers.IntegerField()
    #: Claude's drafts, not yet validated nor deleted.
    drafts = serializers.IntegerField()
    #: Validated translations whose source changed since.
    translations_stale = serializers.IntegerField()


class InterpretationSummaryView(SuperadminView):
    @extend_schema(
        operation_id="admin_interpretations_summary",
        responses=InterpretationSummarySerializer,
    )
    def get(self, request: Request) -> Response:
        count = carry.to_carry(Interpretation.objects.all()).count()
        waiting = Interpretation.objects.filter(status=Interpretation.DRAFT).count()
        stale = Interpretation.objects.filter(
            translation_stale=True, status=Interpretation.VALIDATED
        ).count()
        return Response(
            {"to_carry": count, "drafts": waiting, "translations_stale": stale}
        )


class CarryArticleSerializer(serializers.ModelSerializer[RuleArticle]):
    #: Its whole text (with its included points).
    text = serializers.CharField(read_only=True)

    class Meta:
        model = RuleArticle
        fields = ["id", "number", "title", "text"]
        read_only_fields = fields


class CarrySuggestionSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField(source="article.pk")
    number = serializers.CharField(source="article.number")
    title = serializers.CharField(source="article.title")
    #: Its whole text (with its included points).
    text = serializers.CharField(source="article.text")
    #: Cosine similarity of the stored embeddings (1: the same meaning).
    similarity = serializers.FloatField()


class CarryPairSerializer(serializers.Serializer[Any]):
    number = serializers.CharField()
    old = CarryArticleSerializer()
    #: The article of that number in the edition in force; null: missing there.
    new = CarryArticleSerializer(allow_null=True)
    #: The text or title differs, or the article is missing.
    changed = serializers.BooleanField()
    #: Articles of the edition in force close in meaning, the closest first:
    #: only when the number is missing there or its text was rewritten.
    suggestions = CarrySuggestionSerializer(many=True)
    #: The article to tick from the start: `new`, or a close suggestion; null:
    #: none (the superadmin picks one).
    choice = serializers.IntegerField(allow_null=True)


class CarryReferenceSerializer(serializers.Serializer[Any]):
    """An article number quoted in the title or text of the interpretation."""

    number = serializers.CharField()
    #: The article of that number in the old edition; null: none.
    old = InterpretationArticleSerializer(allow_null=True)
    #: Where it goes: the same number in the edition in force, or else the
    #: closest article in meaning; null: no mapping found.
    new = InterpretationArticleSerializer(allow_null=True)
    #: Set when `new` is a match by meaning, not the same number.
    similarity = serializers.FloatField(allow_null=True)


class CarryTargetSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField(source="pk")
    label = serializers.CharField(source="__str__")


class CarryProposalSerializer(serializers.Serializer[Any]):
    target = CarryTargetSerializer()
    articles = CarryPairSerializer(many=True)
    references = CarryReferenceSerializer(many=True)


class CarrySerializer(serializers.Serializer[dict[str, Any]]):
    """The copy: articles of the edition in force (`carry_wrong_version`)."""

    articles = serializers.PrimaryKeyRelatedField(
        many=True, queryset=RuleArticle.objects.all()
    )
    title = serializers.CharField(max_length=200)
    text = serializers.CharField()
    origin = serializers.CharField(max_length=200, required=False, allow_blank=True)
    date = serializers.DateField(required=False, allow_null=True)


class InterpretationCarryView(SuperadminView):
    @extend_schema(
        operation_id="admin_interpretations_carry_proposal",
        description=(
            "The articles of the edition in force with the same numbers, old and "
            "new texts side by side, articles close in meaning for a number "
            "missing or rewritten, and the article numbers quoted in its text. "
            "409 interpretation_not_to_carry."
        ),
        responses=CarryProposalSerializer,
    )
    def get(self, request: Request, pk: int) -> Response:
        note = get_object_or_404(Interpretation, pk=pk)
        return Response(CarryProposalSerializer(carry.proposal(note)).data)

    @extend_schema(
        operation_id="admin_interpretations_carry",
        description=(
            "Copy it to the edition in force, about the articles chosen; the old "
            "one stays on its edition, `carried`. 409 interpretation_not_to_carry."
        ),
        request=CarrySerializer,
        responses={201: InterpretationSerializer},
    )
    def post(self, request: Request, pk: int) -> Response:
        note = get_object_or_404(Interpretation, pk=pk)
        s = CarrySerializer(data=request.data)
        s.is_valid(raise_exception=True)
        fields = dict(s.validated_data)
        copy = carry.carry(note, fields.pop("articles"), fields, request.user)
        out = InterpretationSerializer(_notes().get(pk=copy.pk)).data
        return Response(out, status=status.HTTP_201_CREATED)


class InterpretationArchiveView(SuperadminView):
    @extend_schema(
        operation_id="admin_interpretations_archive",
        description="Done without a copy. 409 interpretation_not_to_carry.",
        request=None,
        responses=InterpretationSerializer,
    )
    def post(self, request: Request, pk: int) -> Response:
        note = carry.archive(get_object_or_404(Interpretation, pk=pk), request.user)
        return Response(InterpretationSerializer(_notes().get(pk=note.pk)).data)


class CarryDraftSerializer(serializers.Serializer[dict[str, Any]]):
    """The articles of the edition in force the copy is about."""

    articles = serializers.PrimaryKeyRelatedField(
        many=True, queryset=RuleArticle.objects.all(), allow_empty=False
    )


class InterpretationCarryDraftView(SuperadminView):
    @extend_schema(
        operation_id="admin_interpretations_carry_draft",
        description=(
            "Claude rewrites it for the articles chosen in the edition in force: "
            "a draft there (`carried_to`, an earlier one replaced). It stays "
            "`to_carry` until the draft is validated; carried over by hand or "
            "archived, the draft is deleted. 409 interpretation_not_to_carry; "
            "carry_wrong_version, ai_unavailable, ai_refused, ai_bad_output, "
            "ai_not_configured."
        ),
        request=CarryDraftSerializer,
        responses={201: InterpretationSerializer},
    )
    def post(self, request: Request, pk: int) -> Response:
        note = get_object_or_404(Interpretation, pk=pk)
        s = CarryDraftSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        draft = carry.propose(note, s.validated_data["articles"], request.user)
        out = InterpretationSerializer(_notes().get(pk=draft.pk)).data
        return Response(out, status=status.HTTP_201_CREATED)


class DiffSerializer(serializers.Serializer[Any]):
    op = serializers.ChoiceField(choices=["equal", "insert", "delete"])
    text = serializers.CharField()


class RevisionArticleSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    number = serializers.CharField()


class RevisionSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField(source="revision.pk")
    at = serializers.DateTimeField(source="revision.at")
    action = serializers.ChoiceField(
        source="revision.action", choices=InterpretationRevision.ACTIONS
    )
    #: Who did it; null: before the history, or an account deleted since.
    user = serializers.EmailField(source="revision.user.email", allow_null=True)
    title = serializers.CharField(source="revision.title")
    text = serializers.CharField(source="revision.text")
    origin = serializers.CharField(source="revision.origin")
    status = serializers.ChoiceField(
        source="revision.status", choices=Interpretation.STATUSES
    )
    version_label = serializers.CharField(source="revision.version_label")
    #: Its articles then.
    articles = RevisionArticleSerializer(source="revision.articles", many=True)
    #: Its text against the revision before it; null for the first.
    diff = DiffSerializer(many=True, allow_null=True)


class InterpretationHistoryView(SuperadminView):
    @extend_schema(
        operation_id="admin_interpretations_history",
        description=(
            "Its revisions, the latest first: one per creation, edit, "
            "validation, carry-over and archiving, append-only."
        ),
        responses=RevisionSerializer(many=True),
    )
    def get(self, request: Request, pk: int) -> Response:
        note = get_object_or_404(Interpretation, pk=pk)
        rows = [
            {"revision": revision, "diff": diff}
            for revision, diff in history.revisions(note)
        ]
        return Response(RevisionSerializer(rows, many=True).data)


class InterpretationDetailView(
    InterpretationMixin, generics.RetrieveUpdateDestroyAPIView[Interpretation]
):
    http_method_names = ["get", "patch", "delete", "options"]

    def perform_update(self, serializer: Any) -> None:
        before = translate.meaning(serializer.instance)
        with transaction.atomic():
            note = serializer.save()
            history.record(note, InterpretationRevision.EDIT, self.request.user)
            translate.mark_stale(note, before)


class DraftRequestSerializer(serializers.Serializer[dict[str, Any]]):
    """One answer to correct: a « Questions à traiter » row (`question`, the
    answer's id) or a report (`feedback`)."""

    question = serializers.IntegerField(required=False)
    feedback = serializers.IntegerField(required=False)
    #: What is wrong, or the right rule, in a few words.
    correction = serializers.CharField(max_length=2000)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if ("question" in attrs) == ("feedback" in attrs):
            raise serializers.ValidationError("Give question or feedback, not both.")
        return attrs


class InterpretationDraftView(SuperadminView):
    @extend_schema(
        operation_id="admin_interpretations_draft",
        description=(
            "Claude drafts an interpretation correcting this answer (`draft`, "
            "never searched until validated). Its errors: ai_unavailable, "
            "ai_refused, ai_bad_output, ai_not_configured, draft_without_article."
        ),
        request=DraftRequestSerializer,
        responses={201: InterpretationSerializer},
    )
    def post(self, request: Request) -> Response:
        s = DraftRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        if "feedback" in data:
            reply = get_object_or_404(Feedback, pk=data["feedback"]).message
        else:
            reply = get_object_or_404(
                Message, pk=data["question"], role=Message.ASSISTANT
            )
        note = drafts.draft(reply, data["correction"].strip(), request.user)
        out = InterpretationSerializer(_notes().get(pk=note.pk)).data
        return Response(out, status=status.HTTP_201_CREATED)


class InterpretationValidateView(SuperadminView):
    @extend_schema(
        operation_id="admin_interpretations_validate",
        description=(
            "The draft, edited with the fields given if any, is validated: "
            "searched and read by the answers; the answer it was drafted from is "
            "handled. 409 interpretation_not_draft."
        ),
        request=InterpretationSerializer(partial=True),
        responses=InterpretationSerializer,
    )
    def post(self, request: Request, pk: int) -> Response:
        note = get_object_or_404(Interpretation, pk=pk)

        def edit(locked: Interpretation) -> None:
            s = InterpretationSerializer(locked, data=request.data, partial=True)
            s.is_valid(raise_exception=True)
            s.save()

        # A translation of one to review: that one stays, with its text.
        kept = drafts.validate(note, edit, request.user)
        return Response(InterpretationSerializer(_notes().get(pk=kept.pk)).data)


class TranslateRequestSerializer(serializers.Serializer[dict[str, Any]]):
    #: Only these versions (to propose one again); all the others by default.
    versions = serializers.ListField(
        child=serializers.IntegerField(), required=False, allow_empty=False
    )


class TranslationSerializer(serializers.Serializer[Any]):
    version = serializers.IntegerField(source="version.pk")
    version_label = serializers.CharField(source="version")
    language = serializers.CharField(source="version.language")
    #: The draft; null when that version has none of its article numbers.
    interpretation = InterpretationSerializer(allow_null=True)
    #: Its article numbers missing in that version (not linked).
    missing = serializers.ListField(child=serializers.CharField())


class InterpretationTranslateView(SuperadminView):
    @extend_schema(
        operation_id="admin_interpretations_translate",
        description=(
            "Claude translates this validated interpretation into each other "
            "language of its source and edition (active versions; never another "
            "source), about the same article numbers there: drafts of its group, "
            "an earlier draft replaced. A language whose translation is validated "
            "and up to date is skipped; one to review gets a new draft, which "
            "replaces its text once validated. 409 interpretation_not_validated; "
            "ai_unavailable, ai_refused, ai_bad_output, ai_not_configured."
        ),
        request=TranslateRequestSerializer,
        responses={201: TranslationSerializer(many=True)},
    )
    def post(self, request: Request, pk: int) -> Response:
        note = get_object_or_404(
            Interpretation.objects.select_related("version"), pk=pk
        )
        s = TranslateRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        done = translate.propose(note, request.user, s.validated_data.get("versions"))
        drafts_ = _notes().in_bulk(
            [t.interpretation.pk for t in done if t.interpretation]
        )
        for t in done:
            if t.interpretation:
                t.interpretation = drafts_[t.interpretation.pk]
        out = TranslationSerializer(done, many=True).data
        return Response(out, status=status.HTTP_201_CREATED)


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
