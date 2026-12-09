"""The user's own conversations: ask, read again, delete, report an answer."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date
from typing import Any

from django.db.models import Prefetch, QuerySet
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import generics, serializers, status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from apps.api.errors import ServiceError
from apps.api.views.base import Pages
from apps.chat import quota, slots
from apps.chat.answer import ask
from apps.chat.models import Conversation, Feedback, Message, MessageCitation
from apps.chat.throttles import AskRateThrottle
from apps.rules.tree import reader
from apps.search.search import MAX_QUESTION


class CitationSerializer(serializers.ModelSerializer[MessageCitation]):
    #: The article page to open: the rule that contains the cited article (or the
    #: first article the interpretation is about); null once deleted.
    link = serializers.SerializerMethodField()

    class Meta:
        model = MessageCitation
        fields = ["position", "label", "quote", "article", "interpretation", "link"]
        read_only_fields = fields

    def get_link(self, citation: MessageCitation) -> int | None:
        article = citation.article or (
            citation.interpretation.first_article if citation.interpretation else None
        )
        return reader(article).pk if article else None


class MessageSerializer(serializers.ModelSerializer[Message]):
    citations = CitationSerializer(many=True, read_only=True)
    #: The user reported this answer.
    reported = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            "id",
            "role",
            "text",
            "covered",
            "created_at",
            "citations",
            "reported",
        ]
        read_only_fields = fields

    def get_reported(self, message: Message) -> bool:
        return hasattr(message, "feedback")


class ConversationSerializer(serializers.ModelSerializer[Conversation]):
    class Meta:
        model = Conversation
        fields = ["id", "title", "created_at", "updated_at"]
        read_only_fields = fields


class ConversationDetailSerializer(ConversationSerializer):
    messages = serializers.SerializerMethodField()

    class Meta(ConversationSerializer.Meta):
        fields = [*ConversationSerializer.Meta.fields, "messages"]
        read_only_fields = fields

    @extend_schema_field(MessageSerializer(many=True))
    def get_messages(self, conversation: Conversation) -> Any:
        citations = MessageCitation.objects.select_related(
            "article__parent__parent", "interpretation"
        ).prefetch_related("interpretation__articles__parent__parent")
        messages = conversation.messages.select_related("feedback").prefetch_related(
            Prefetch("citations", queryset=citations)
        )
        return MessageSerializer(messages, many=True).data


class AskSerializer(serializers.Serializer[dict[str, Any]]):
    question = serializers.CharField(max_length=MAX_QUESTION)
    #: Continue this conversation; none starts a new one.
    conversation = serializers.IntegerField(required=False, allow_null=True)


class FeedbackSerializer(serializers.Serializer[dict[str, Any]]):
    message = serializers.IntegerField()
    comment = serializers.CharField(max_length=2000, allow_blank=True, default="")


def _mine(request: Request) -> QuerySet[Conversation]:
    return Conversation.objects.filter(user=request.user)


def _frames(conversation: Conversation, question: str, day: date) -> Iterator[str]:
    for kind, data in ask(conversation, question, day):
        if kind == "done":
            message = Message.objects.get(pk=data["message"])
            data = {"message": MessageSerializer(message).data}
        yield f"event: {kind}\ndata: {json.dumps(data, default=str)}\n\n"


class _AskResponse(StreamingHttpResponse):
    """Gives the slot back when closed, even if nothing was ever read."""

    slot = ""

    def close(self) -> None:
        try:
            super().close()
        finally:
            slots.release(self.slot)


class AskView(APIView):
    throttle_classes = [UserRateThrottle, AskRateThrottle]

    @extend_schema(
        operation_id="ask",
        description=(
            "Server-sent events: `start` {conversation}, `delta` {text}, then `done` "
            "{message} or `error` {code}."
        ),
        request=AskSerializer,
        responses={(200, "text/event-stream"): OpenApiTypes.STR},
    )
    def post(self, request: Request) -> StreamingHttpResponse:
        s = AskSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        question = s.validated_data["question"]
        pk = s.validated_data.get("conversation")
        conversation = get_object_or_404(_mine(request), pk=pk) if pk else None
        slot = slots.take(request.user)
        try:
            # Taken now: given back by `ask` only if the server fails.
            day = quota.take(request.user)
        except ServiceError:
            slots.release(slot)
            raise
        if conversation is None:
            conversation = Conversation.objects.create(
                user=request.user, title=" ".join(question.split())[:200]
            )
        response = _AskResponse(
            _frames(conversation, question, day), content_type="text/event-stream"
        )
        response.slot = slot
        response["Cache-Control"] = "no-store"
        response["X-Accel-Buffering"] = "no"  # nginx: send each event at once
        return response


class ConversationListView(generics.ListAPIView[Conversation]):
    serializer_class = ConversationSerializer
    pagination_class = Pages
    queryset = Conversation.objects.none()  # for the schema

    def get_queryset(self) -> QuerySet[Conversation]:
        return _mine(self.request)


class ConversationDetailView(generics.RetrieveDestroyAPIView[Conversation]):
    serializer_class = ConversationDetailSerializer
    queryset = Conversation.objects.none()  # for the schema

    def get_queryset(self) -> QuerySet[Conversation]:
        return _mine(self.request)


class FeedbackView(APIView):
    @extend_schema(
        operation_id="feedback", request=FeedbackSerializer, responses={204: None}
    )
    def post(self, request: Request) -> Response:
        s = FeedbackSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        message = get_object_or_404(
            Message,
            pk=s.validated_data["message"],
            role=Message.ASSISTANT,
            conversation__user=request.user,
        )
        Feedback.objects.update_or_create(
            message=message,
            defaults={"comment": s.validated_data["comment"], "handled": False},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class UsageSerializer(serializers.Serializer[dict[str, Any]]):
    #: Name of the plan in force; null for a superadmin (no limit).
    plan = serializers.CharField(allow_null=True)
    #: Questions a day; null = unlimited.
    limit = serializers.IntegerField(allow_null=True)
    used = serializers.IntegerField()
    remaining = serializers.IntegerField(allow_null=True)
    #: When `used` goes back to 0.
    resets_at = serializers.DateTimeField()


class UsageView(APIView):
    @extend_schema(operation_id="usage", responses=UsageSerializer)
    def get(self, request: Request) -> Response:
        return Response(UsageSerializer(quota.status(request.user)).data)
