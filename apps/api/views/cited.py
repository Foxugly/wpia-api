"""The articles an answer cited, for the superadmin who interprets them."""

from __future__ import annotations

from rest_framework import serializers

from apps.chat.models import MessageCitation
from apps.rules.tree import reader

#: Prefetch for a queryset of answers (prefix it for feedback: « message__ »).
PREFETCH = "citations__article__parent__parent__parent"


class CitedSerializer(serializers.ModelSerializer[MessageCitation]):
    """`article`: what to interpret — the rule an included point is read in; null
    when the article was deleted or the citation is an interpretation."""

    article = serializers.SerializerMethodField()
    version = serializers.SerializerMethodField()

    class Meta:
        model = MessageCitation
        fields = ["position", "label", "article", "version"]

    def get_article(self, citation: MessageCitation) -> int | None:
        return reader(citation.article).pk if citation.article else None

    def get_version(self, citation: MessageCitation) -> int | None:
        return citation.article.version_id if citation.article else None
