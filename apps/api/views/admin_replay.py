"""Superadmin: an answer replayed after a correction, and the eval cases."""

from __future__ import annotations

from typing import Any

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import generics, serializers
from rest_framework.request import Request
from rest_framework.response import Response

from apps.api.access import SuperadminView
from apps.api.views.admin_rules import DraftRequestSerializer
from apps.api.views.base import Pages
from apps.api.views.cited import CitedSerializer
from apps.chat.models import Feedback, Message
from apps.chat.replay import replay
from apps.search.models import EvalCase

#: The longest source slug (RuleSource.slug) and article number.
SLUG_MAX = 60
NUMBER_MAX = 40


class ReplayRequestSerializer(DraftRequestSerializer):
    """One answer: a « Questions à traiter » row (`question`, the answer's id)
    or a report (`feedback`)."""

    correction = None  # type: ignore[assignment]


class ReplaySerializer(serializers.Serializer[Any]):
    question = serializers.CharField()
    #: The answer given then, with its [n] markers, and its citations.
    previous_text = serializers.CharField()
    previous_citations = CitedSerializer(many=True)
    #: The new answer, with its [n] markers.
    text = serializers.CharField()
    #: False: not covered by the rules, or no citation.
    covered = serializers.BooleanField()
    citations = CitedSerializer(many=True)
    #: Source slug > article numbers of the validated interpretations drafted
    #: from this answer (to prefill a test case).
    expected = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField())
    )


class ReplayView(SuperadminView):
    @extend_schema(
        operation_id="admin_replay",
        description=(
            "The question of this answer asked again, as a real answer is made "
            "(search, the rules in force and their interpretations, the same "
            "prompt), but never reusing a stored answer, saving nothing and "
            "using no one's quota; billed as `replay`. Waits for the whole "
            "answer. question_gone, ai_unavailable, ai_refused, ai_bad_output, "
            "ai_not_configured."
        ),
        request=ReplayRequestSerializer,
        responses=ReplaySerializer,
    )
    def post(self, request: Request) -> Response:
        s = ReplayRequestSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        if "feedback" in data:
            reply = get_object_or_404(Feedback, pk=data["feedback"]).message
        else:
            reply = get_object_or_404(
                Message, pk=data["question"], role=Message.ASSISTANT
            )
        return Response(ReplaySerializer(replay(reply, request.user)).data)


class EvalCaseSerializer(serializers.ModelSerializer[EvalCase]):
    #: Source slug (or « * »: any source) > article numbers; {}: out of scope.
    articles = serializers.DictField(
        child=serializers.ListField(
            child=serializers.CharField(max_length=NUMBER_MAX), allow_empty=False
        )
    )
    created_by = serializers.EmailField(
        source="created_by.email", read_only=True, allow_null=True
    )

    class Meta:
        model = EvalCase
        fields = [
            "id",
            "question",
            "language",
            "articles",
            "message",
            "created_by",
            "created_at",
        ]
        read_only_fields = ["id", "created_by", "created_at"]

    def validate_articles(self, value: dict[str, list[str]]) -> dict[str, list[str]]:
        out = {}
        for key, numbers in value.items():
            key = key.strip()
            if not key or len(key) > SLUG_MAX:
                raise serializers.ValidationError("A source slug is expected.")
            out[key] = list(dict.fromkeys(n.strip() for n in numbers))
        return out


class EvalCaseListView(SuperadminView, generics.ListCreateAPIView[EvalCase]):
    """The questions added to the search regression set (`run_eval --from-db`)."""

    serializer_class = EvalCaseSerializer
    pagination_class = Pages
    queryset = EvalCase.objects.select_related("created_by")

    def perform_create(self, serializer: Any) -> None:
        serializer.save(created_by=self.request.user)


class EvalCaseDetailView(SuperadminView, generics.DestroyAPIView[EvalCase]):
    serializer_class = EvalCaseSerializer
    queryset = EvalCase.objects.all()
