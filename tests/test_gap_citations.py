"""The articles an answer cited, on the superadmin's lists, to interpret them."""

from __future__ import annotations

import pytest

from apps.chat.models import Conversation, Feedback, Message, MessageCitation
from apps.rules.models import RuleArticle, RuleSource, RuleVersion
from tests.factories import client_for, make_admin, make_user

pytestmark = pytest.mark.django_db
API = "/api/v1/admin/"


@pytest.fixture
def answer():
    source = RuleSource.objects.create(slug="wa", name="WA")
    version = RuleVersion.objects.create(
        source=source, edition="2030", language="en", state="ready"
    )
    rule = RuleArticle.objects.create(
        version=version, number="2.2", position=1, text="Rule"
    )
    point = RuleArticle.objects.create(
        version=version,
        number="2.2.1",
        position=2,
        text="Point",
        parent=rule,
        included=True,
    )
    conversation = Conversation.objects.create(user=make_user("p@x.be"))
    Message.objects.create(conversation=conversation, role=Message.USER, text="q?")
    message = Message.objects.create(
        conversation=conversation, role=Message.ASSISTANT, text="a", covered=False
    )
    MessageCitation.objects.create(
        message=message, article=point, position=1, label="WA 2.2.1", quote="Point"
    )
    MessageCitation.objects.create(
        message=message, article=None, position=2, label="old", quote="gone"
    )
    Feedback.objects.create(message=message, comment="Faux")
    return {"message": message, "rule": rule, "version": version}


def _expected(answer) -> list[dict]:
    return [
        {
            "position": 1,
            "label": "WA 2.2.1",
            # An included point is interpreted through the rule it is read in.
            "article": answer["rule"].pk,
            "version": answer["version"].pk,
        },
        {"position": 2, "label": "old", "article": None, "version": None},
    ]


def test_the_questions_list_the_articles_cited(answer) -> None:
    admin = client_for(make_admin())
    row = admin.get(f"{API}questions/").json()["results"][0]
    assert row["citations"] == _expected(answer)


def test_the_reports_list_the_articles_cited(answer) -> None:
    admin = client_for(make_admin())
    row = admin.get(f"{API}feedback/").json()["results"][0]
    assert row["citations"] == _expected(answer)
