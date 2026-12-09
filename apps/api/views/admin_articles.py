"""Superadmin: include a sub-article in its parent's rule, or dissociate it."""

from __future__ import annotations

from typing import Any

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from apps.api.access import SuperadminView
from apps.api.views.rules import ArticleDetailSerializer
from apps.rules.models import RuleArticle
from apps.rules.services import set_included


class ArticleIncludedSerializer(serializers.Serializer[Any]):
    included = serializers.BooleanField()


class ArticleIncludedView(SuperadminView):
    @extend_schema(
        operation_id="admin_articles_partial_update",
        request=ArticleIncludedSerializer,
        responses=ArticleDetailSerializer,
    )
    def patch(self, request: Request, pk: int) -> Response:
        body = ArticleIncludedSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        article = get_object_or_404(
            RuleArticle.objects.select_related("version__source"), pk=pk
        )
        set_included(article, body.validated_data["included"])
        return Response(ArticleDetailSerializer(article).data)
