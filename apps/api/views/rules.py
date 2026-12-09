"""Read and search the official texts."""

from __future__ import annotations

from typing import Any

from django.db.models import Prefetch, Q, QuerySet
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from rest_framework import generics, serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from apps.chat.models import MessageCitation
from apps.chat.throttles import SearchRateThrottle
from apps.rules.models import Interpretation, RuleArticle, RuleVersion
from apps.rules.tree import (
    ancestors,
    included_points,
    neighbours,
    reader,
    whole_text,
)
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
    #: The rules, each with its included points (apps.rules.tree).
    articles = serializers.SerializerMethodField()

    class Meta(RuleVersionSerializer.Meta):
        fields = [*RuleVersionSerializer.Meta.fields, "articles"]
        read_only_fields = fields

    @extend_schema_field(ArticleSerializer(many=True))
    def get_articles(self, version: RuleVersion) -> list[dict[str, Any]]:
        included = included_points(version)
        rules = [a for a in version.articles.all() if not a.included]
        out = ArticleSerializer(rules, many=True).data
        for row, rule in zip(out, rules, strict=True):
            row["text"] = whole_text(rule, included)
        return list(out)


class InterpretationOutSerializer(serializers.ModelSerializer[Interpretation]):
    class Meta:
        model = Interpretation
        fields = ["id", "title", "text", "origin", "date"]
        read_only_fields = fields


class SubArticleSerializer(serializers.ModelSerializer[RuleArticle]):
    #: Its own text with the points included in it.
    text = serializers.CharField(read_only=True)

    class Meta:
        model = RuleArticle
        fields = ["id", "number", "title", "included", "text"]
        read_only_fields = fields


class ArticleLinkSerializer(serializers.ModelSerializer[RuleArticle]):
    class Meta:
        model = RuleArticle
        fields = ["id", "number", "title"]
        read_only_fields = fields


class ArticleDetailSerializer(ArticleSerializer):
    version = RuleVersionSerializer(read_only=True)
    interpretations = InterpretationOutSerializer(many=True, read_only=True)
    #: Its direct sub-articles: included ones are part of this rule.
    children = serializers.SerializerMethodField()
    ancestors = serializers.SerializerMethodField()
    #: The rules read before and after it (included points skipped).
    previous = serializers.SerializerMethodField()
    next = serializers.SerializerMethodField()

    class Meta(ArticleSerializer.Meta):
        fields = [
            *ArticleSerializer.Meta.fields,
            "included",
            "version",
            "interpretations",
            "children",
            "ancestors",
            "previous",
            "next",
        ]
        read_only_fields = fields

    @extend_schema_field(ArticleLinkSerializer(many=True))
    def get_ancestors(self, article: RuleArticle) -> list[dict[str, Any]]:
        """From the chapter down to its parent."""
        return list(ArticleLinkSerializer(ancestors(article), many=True).data)

    @extend_schema_field(ArticleLinkSerializer(allow_null=True))
    def get_previous(self, article: RuleArticle) -> dict[str, Any] | None:
        """The rule read before it; none in an old edition (not readable)."""
        return self._link(self._neighbours(article)[0])

    @extend_schema_field(ArticleLinkSerializer(allow_null=True))
    def get_next(self, article: RuleArticle) -> dict[str, Any] | None:
        """The rule read after it; none in an old edition (not readable)."""
        return self._link(self._neighbours(article)[1])

    def _neighbours(
        self, article: RuleArticle
    ) -> tuple[RuleArticle | None, RuleArticle | None]:
        cache: dict[int, Any] = self.context.setdefault("neighbours", {})
        if article.pk not in cache:
            active = article.version.active
            cache[article.pk] = neighbours(article) if active else (None, None)
        return cache[article.pk]  # type: ignore[no-any-return]

    @staticmethod
    def _link(article: RuleArticle | None) -> dict[str, Any] | None:
        return dict(ArticleLinkSerializer(article).data) if article else None

    @extend_schema_field(SubArticleSerializer(many=True))
    def get_children(self, article: RuleArticle) -> list[dict[str, Any]]:
        included = included_points(article.version)
        children = list(article.children.order_by("position"))
        for child in children:
            child.text = whole_text(child, included)
        return list(SubArticleSerializer(children, many=True).data)


class HitSerializer(serializers.Serializer[Any]):
    version = RuleVersionSerializer(read_only=True)
    article = serializers.SerializerMethodField()
    number = serializers.CharField(read_only=True)
    title = serializers.SerializerMethodField()
    text = serializers.SerializerMethodField()

    def get_article(self, hit: Any) -> int:
        """The article; an interpretation's first one."""
        return hit.articles[0].pk  # type: ignore[no-any-return]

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
    """One article in force, or of an old edition one of the user's answers cites.

    Not the others: an import may never have been activated."""

    serializer_class = ArticleDetailSerializer
    queryset = RuleArticle.objects.none()  # for the schema

    def get_queryset(self) -> QuerySet[RuleArticle]:
        cited = MessageCitation.objects.filter(
            message__conversation__user=self.request.user.pk
        )
        articles = cited.exclude(article=None).values("article")
        interpreted = cited.exclude(interpretation=None).values(
            "interpretation__articles"
        )
        mine = RuleArticle.objects.filter(
            Q(pk__in=articles) | Q(pk__in=interpreted)
        ).select_related("parent__parent__parent")
        # And the rule a cited point is now included in (CitationSerializer.link),
        # nothing else of that version.
        shown = {pk for a in mine for pk in (a.pk, reader(a).pk)}
        return (
            RuleArticle.objects.filter(
                Q(version__active=True)
                | Q(pk__in=shown, version__state=RuleVersion.READY)
            )
            .select_related("version__source")
            .prefetch_related(
                Prefetch(
                    "interpretations",
                    queryset=Interpretation.objects.filter(
                        status=Interpretation.VALIDATED
                    ),
                )
            )
        )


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
