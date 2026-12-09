"""Superadmin: what the AI cost, in tokens and in USD (list prices, AI_PRICES)."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count, Q, QuerySet, Sum
from django.db.models.functions import TruncDate
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, serializers
from rest_framework.request import Request
from rest_framework.response import Response

from apps.ai.models import AIUsage
from apps.api.access import SuperadminView
from apps.api.views.base import Pages
from apps.chat import quota
from apps.chat.models import Message

MAX_DAYS = 366
TOKENS = ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"]


def _sums() -> dict[str, Any]:
    out: dict[str, Any] = {name: Sum(name, default=0) for name in TOKENS}
    out["cost"] = Sum("cost")
    out["questions"] = Count("pk", filter=Q(kind="ask"))
    return out


def _money() -> serializers.DecimalField:
    # Empty when no call of the group has a known price.
    return serializers.DecimalField(max_digits=14, decimal_places=8, allow_null=True)


class _Sums(serializers.Serializer[Any]):
    questions = serializers.IntegerField()
    input_tokens = serializers.IntegerField()
    output_tokens = serializers.IntegerField()
    cache_read_tokens = serializers.IntegerField()
    cache_write_tokens = serializers.IntegerField()
    cost = _money()


class UsageDaySerializer(_Sums):
    day = serializers.DateField()


class UsageAccountSerializer(_Sums):
    #: Empty once the account is deleted.
    email = serializers.EmailField(allow_null=True)


class UsageModelSerializer(_Sums):
    kind = serializers.CharField()
    model = serializers.CharField()
    calls = serializers.IntegerField()


class UsageStatsSerializer(serializers.Serializer[Any]):
    since = serializers.DateField()
    totals = _Sums()
    by_day = UsageDaySerializer(many=True)
    by_user = UsageAccountSerializer(many=True)
    by_model = UsageModelSerializer(many=True)


class UsageStatsView(SuperadminView):
    @extend_schema(
        parameters=[
            OpenApiParameter("days", OpenApiTypes.INT, description="1 to 366, 30")
        ],
        responses=UsageStatsSerializer,
    )
    def get(self, request: Request) -> Response:
        try:
            days = min(max(int(request.query_params.get("days", 30)), 1), MAX_DAYS)
        except ValueError:
            days = 30
        zone = ZoneInfo(settings.QUOTA_TIME_ZONE)
        since = quota.today() - timedelta(days=days - 1)
        calls = AIUsage.objects.filter(
            at__gte=datetime.combine(since, time.min, tzinfo=zone)
        )
        by_day = (
            calls.annotate(day=TruncDate("at", tzinfo=zone))
            .values("day")
            .annotate(**_sums())
            .order_by("day")
        )
        by_user = (
            calls.filter(user__isnull=False)
            .values("user", "user__email")
            .annotate(**_sums())
            .order_by("-questions", "user")[:50]
        )
        by_model = (
            calls.values("kind", "model")
            .annotate(calls=Count("pk"), **_sums())
            .order_by("kind", "model")
        )
        body = {
            "since": since,
            "totals": calls.aggregate(**_sums()),
            "by_day": list(by_day),
            "by_user": [{**row, "email": row["user__email"]} for row in by_user],
            "by_model": list(by_model),
        }
        return Response(UsageStatsSerializer(body).data)


class QuestionCostSerializer(serializers.ModelSerializer[Any]):
    email = serializers.EmailField(source="conversation.user.email", allow_null=True)
    calls = serializers.IntegerField()
    input_tokens = serializers.IntegerField()
    output_tokens = serializers.IntegerField()
    cache_read_tokens = serializers.IntegerField()
    cache_write_tokens = serializers.IntegerField()
    cost = _money()

    class Meta:
        model = Message
        fields = [
            "id",
            "created_at",
            "email",
            "text",
            "calls",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "cost",
        ]


class QuestionCostListView(SuperadminView, generics.ListAPIView[Any]):
    """The questions asked, newest first, with what answering each one cost."""

    serializer_class = QuestionCostSerializer
    pagination_class = Pages

    def get_queryset(self) -> QuerySet[Message]:
        sums = {name: Sum(f"usage__{name}", default=0) for name in TOKENS}
        return (
            Message.objects.filter(role=Message.USER)
            .annotate(calls=Count("usage"), cost=Sum("usage__cost"), **sums)
            .filter(calls__gt=0)
            .select_related("conversation__user")
            .order_by("-pk")
        )
