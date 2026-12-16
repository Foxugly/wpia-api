"""Superadmin: « Questions à traiter », the answers that showed a gap in the rules.

An answer is listed when it is not covered (`Message.covered` False), reported
(`Feedback`) or names articles it was not given (`Message.unread_citations`, by
program: not a report, its reader sees nothing).
A row is the answer; its question is the user message before it."""

from __future__ import annotations

from typing import Any, Literal

from django.db import transaction
from django.db.models import (
    BooleanField,
    ExpressionWrapper,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
)
from django.db.models.functions import Coalesce
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from rest_framework import generics, serializers

from apps.api.access import SuperadminView
from apps.api.errors import ServiceError
from apps.api.views.admin_usage import _since, _start
from apps.api.views.base import Pages
from apps.api.views.cited import PREFETCH, CitedSerializer
from apps.chat.models import Feedback, Message

NOT_COVERED = "not_covered"
FEEDBACK = "feedback"
CITATION_UNREAD = "citation_unread"
REASONS = [NOT_COVERED, FEEDBACK, CITATION_UNREAD]
#: Some article named was not read.
UNREAD = ~Q(unread_citations=[])
BOOLEANS = {"true": True, "false": False}
COMMENT_MAX = Feedback._meta.get_field("comment").max_length


def _gaps() -> QuerySet[Message]:
    asked = Message.objects.filter(
        conversation=OuterRef("conversation"),
        role=Message.USER,
        pk__lt=OuterRef("pk"),
    ).order_by("-pk")
    return (
        Message.objects.filter(role=Message.ASSISTANT)
        .filter(Q(covered=False) | Q(feedback__isnull=False) | UNREAD)
        .annotate(
            question_id=Subquery(asked.values("pk")[:1]),
            question=Subquery(asked.values("text")[:1]),
            report_handled=Coalesce("feedback__handled", False),
        )
        .annotate(
            # A report handled from the « Signalements » page counts too.
            is_handled=ExpressionWrapper(
                Q(handled=True) | Q(report_handled=True),
                output_field=BooleanField(),
            ),
        )
        .select_related("conversation__user", "feedback")
        .prefetch_related(PREFETCH)
    )


def _feedback(message: Message) -> Feedback | None:
    try:
        return message.feedback
    except Feedback.DoesNotExist:
        return None


class QuestionGapSerializer(serializers.ModelSerializer[Message]):
    question_id = serializers.IntegerField(read_only=True, allow_null=True)
    question = serializers.CharField(read_only=True, allow_null=True)
    email = serializers.EmailField(source="conversation.user.email", read_only=True)
    answer = serializers.CharField(source="text", read_only=True)
    reasons = serializers.SerializerMethodField()
    #: The reporter's comment; null when the answer was not reported. The
    #: superadmin may replace it (a report only: 400 not_reported otherwise).
    comment = serializers.CharField(
        source="feedback.comment",
        max_length=COMMENT_MAX,
        allow_blank=True,
        allow_null=True,
        required=False,
    )
    #: The article numbers named but not read (reason `citation_unread`).
    unread_citations = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )
    handled = serializers.BooleanField(source="is_handled")
    citations = CitedSerializer(many=True, read_only=True)

    class Meta:
        model = Message
        fields = [
            "id",
            "created_at",
            "question_id",
            "email",
            "question",
            "answer",
            "reasons",
            "comment",
            "unread_citations",
            "handled",
            "citations",
        ]
        read_only_fields = ["id", "created_at"]

    @extend_schema_field(
        serializers.ListField(child=serializers.ChoiceField(choices=REASONS))
    )
    def get_reasons(self, message: Message) -> list[str]:
        out = [NOT_COVERED] if message.covered is False else []
        if _feedback(message) is not None:
            out.append(FEEDBACK)
        if message.unread_citations:
            out.append(CITATION_UNREAD)
        return out

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if "feedback" in attrs:
            if attrs["feedback"]["comment"] is None:
                raise serializers.ValidationError({"comment": "May not be null."})
            if self.instance is not None and _feedback(self.instance) is None:
                raise ServiceError("not_reported", "Nobody reported this answer.")
        return attrs

    def update(self, message: Message, validated_data: dict[str, Any]) -> Message:
        with transaction.atomic():
            if "is_handled" in validated_data:
                handled = validated_data["is_handled"]
                message.handled = handled
                message.save(update_fields=["handled"])
                Feedback.objects.filter(message=message).update(handled=handled)
            if "feedback" in validated_data:
                comment = validated_data["feedback"]["comment"]
                Feedback.objects.filter(message=message).update(comment=comment)
        return _gaps().get(pk=message.pk)


def _flag(params: Any, name: Literal["handled"]) -> bool | None:
    value = params.get(name)
    if value is None or value == "":
        return None
    if value not in BOOLEANS:
        raise ServiceError("invalid_filter", f"{name}: true or false.")
    return BOOLEANS[value]


@extend_schema(
    parameters=[
        OpenApiParameter("reason", OpenApiTypes.STR, enum=REASONS),
        OpenApiParameter("handled", OpenApiTypes.BOOL),
        OpenApiParameter("days", OpenApiTypes.INT, description="the last 1 to 366"),
    ]
)
class QuestionGapListView(SuperadminView, generics.ListAPIView[Message]):
    """The answers not covered, reported or naming unread articles, newest
    first."""

    serializer_class = QuestionGapSerializer
    pagination_class = Pages

    def get_queryset(self) -> QuerySet[Message]:
        out = _gaps()
        params = self.request.query_params
        if reason := params.get("reason"):
            if reason == NOT_COVERED:
                out = out.filter(covered=False)
            elif reason == FEEDBACK:
                out = out.filter(feedback__isnull=False)
            elif reason == CITATION_UNREAD:
                out = out.filter(UNREAD)
            else:
                raise ServiceError(
                    "invalid_filter",
                    "reason: not_covered, feedback or citation_unread.",
                )
        handled = _flag(params, "handled")
        if handled is not None:
            out = out.filter(is_handled=handled)
        if days := params.get("days"):
            out = out.filter(created_at__gte=_start(_since(days)))
        return out.order_by("-pk")


class QuestionGapDetailView(SuperadminView, generics.UpdateAPIView[Message]):
    """Mark a row handled (its report too), or not; replace its report's
    comment (400 not_reported when nobody reported it)."""

    http_method_names = ["patch", "options"]
    serializer_class = QuestionGapSerializer

    def get_queryset(self) -> QuerySet[Message]:
        return _gaps()
