"""Superadmin: an answer replayed after a correction, and the eval cases."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import generics, serializers
from rest_framework.request import Request
from rest_framework.response import Response

from apps.ai.models import AIUsage
from apps.api.access import SuperadminView
from apps.api.errors import ServiceError
from apps.api.views.admin_questions import QuestionGapSerializer, _gaps
from apps.api.views.admin_rules import DraftRequestSerializer
from apps.api.views.admin_usage import _money
from apps.api.views.base import Pages
from apps.api.views.cited import CitedSerializer
from apps.chat.models import Feedback, Message
from apps.chat.replay import KIND, related, replay
from apps.rules.models import Interpretation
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


#: The last replays (or answers) whose cost estimates the next one.
COST_SAMPLE = 20


def _unit_cost() -> Decimal | None:
    """What one replay should cost: the average of the last ones priced, or of
    the last answers when nothing was replayed yet; None when nothing is known."""
    for kind in (KIND, "ask"):
        costs = list(
            AIUsage.objects.filter(kind=kind, cost__isnull=False)
            .order_by("-at", "-pk")
            .values_list("cost", flat=True)[:COST_SAMPLE]
        )
        if costs:
            return sum(costs, Decimal(0)) / len(costs)
    return None


class RelatedQuestionSerializer(QuestionGapSerializer):
    #: The answer the interpretation was drafted from (listed even handled).
    drafted_from = serializers.SerializerMethodField()

    class Meta(QuestionGapSerializer.Meta):
        fields = [*QuestionGapSerializer.Meta.fields, "drafted_from"]

    def get_drafted_from(self, message: Message) -> bool:
        return message.pk in self.context["drafted"]


class RelatedReplaysSerializer(serializers.Serializer[Any]):
    count = serializers.IntegerField()
    #: USD, the average of the last replays; null when unknown.
    unit_cost = _money()
    estimated_cost = _money()
    questions = RelatedQuestionSerializer(many=True)


class InterpretationReplaysView(SuperadminView):
    @extend_schema(
        operation_id="admin_interpretations_replays",
        description=(
            "The flagged answers (not covered or reported) this validated "
            "interpretation answers, newest first: the open ones citing one of "
            "its rules (any edition or language of its source, or a point "
            "included in it), it or one of its translations, and the ones it "
            "was drafted from, even handled. Each is to replay with "
            "`admin/replay/`, one after the other; the cost is estimated from "
            "the last replays. 409 interpretation_not_validated."
        ),
        responses=RelatedReplaysSerializer,
    )
    def get(self, request: Request, pk: int) -> Response:
        note = get_object_or_404(
            Interpretation.objects.select_related("version").prefetch_related(
                "articles"
            ),
            pk=pk,
        )
        if note.status != Interpretation.VALIDATED:
            raise ServiceError(
                "interpretation_not_validated",
                "Only a validated interpretation is read by the answers.",
                409,
            )
        cited, drafted = related(note)
        rows = list(
            _gaps()
            .filter(
                Q(pk__in=cited, is_handled=False) | Q(pk__in=drafted),
            )
            .order_by("-pk")
        )
        unit = _unit_cost()
        out = {
            "count": len(rows),
            "unit_cost": unit,
            "estimated_cost": None if unit is None else unit * len(rows),
            "questions": rows,
        }
        return Response(
            RelatedReplaysSerializer(out, context={"drafted": drafted}).data
        )
