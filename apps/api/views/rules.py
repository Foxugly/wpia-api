"""Read and search the official texts."""

from __future__ import annotations

from typing import Any

from django.db.models import QuerySet
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from apps.chat.throttles import SearchRateThrottle
from apps.rules.models import Interpretation, RuleArticle, RuleVersion
from apps.search.search import search


class RuleVersionSerializer(serializers.ModelSerializer[RuleVersion]):
    source = serializers.CharField(source="source.name", read_only=True)

    class Meta:
        model = RuleVersion
        fields = [
            "id",
            "source",
            "edition",
            "language",
            "valid_from",
            "valid_to",
            "active",
        ]
        read_only_fields = fields


class ArticleSerializer(serializers.ModelSerializer[RuleArticle]):
    class Meta:
        model = RuleArticle
        fields = ["id", "number", "title", "section", "parent", "text"]
        read_only_fields = fields


class RuleVersionDetailSerializer(RuleVersionSerializer):
    articles = ArticleSerializer(many=True, read_only=True)

    class Meta(RuleVersionSerializer.Meta):
        fields = [*RuleVersionSerializer.Meta.fields, "articles"]
        read_only_fields = fields


class InterpretationOutSerializer(serializers.ModelSerializer[Interpretation]):
    class Meta:
        model = Interpretation
        fields = ["id", "title", "text", "origin", "date"]
        read_only_fields = fields


class ArticleDetailSerializer(ArticleSerializer):
    version = RuleVersionSerializer(read_only=True)
    interpretations = InterpretationOutSerializer(many=True, read_only=True)

    class Meta(ArticleSerializer.Meta):
        fields = [*ArticleSerializer.Meta.fields, "version", "interpretations"]
        read_only_fields = fields


class HitSerializer(serializers.Serializer[Any]):
    version = RuleVersionSerializer(read_only=True)
    article = serializers.SerializerMethodField()
    number = serializers.CharField(read_only=True)
    title = serializers.SerializerMethodField()
    text = serializers.SerializerMethodField()

    def get_article(self, hit: Any) -> int:
        return (hit.article or hit.interpretation.article).pk

    def get_title(self, hit: Any) -> str:
        return (hit.article or hit.interpretation).title

    def get_text(self, hit: Any) -> str:
        return (hit.article or hit.interpretation).text


class RuleListView(generics.ListAPIView[RuleVersion]):
    """The versions in force."""

    serializer_class = RuleVersionSerializer
    pagination_class = None
    queryset = RuleVersion.objects.filter(active=True).select_related("source")


class RuleDetailView(generics.RetrieveAPIView[RuleVersion]):
    """A whole version in force, article by article."""

    serializer_class = RuleVersionDetailSerializer
    queryset = RuleListView.queryset.prefetch_related("articles")


class ArticleView(generics.RetrieveAPIView[RuleArticle]):
    """One article, of any version: an old answer may cite an old edition."""

    serializer_class = ArticleDetailSerializer

    queryset: QuerySet[RuleArticle] = RuleArticle.objects.select_related(
        "version__source"
    ).prefetch_related("interpretations")


class RuleSearchView(APIView):
    throttle_classes = [UserRateThrottle, SearchRateThrottle]

    @extend_schema(
        operation_id="rules_search",
        parameters=[OpenApiParameter("q", OpenApiTypes.STR, required=True)],
        responses=HitSerializer(many=True),
    )
    def get(self, request: Request) -> Response:
        hits = search(request.query_params.get("q", ""), limit=20, user=request.user)
        return Response(HitSerializer(hits, many=True).data)
