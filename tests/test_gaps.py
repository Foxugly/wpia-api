"""The superadmin's « Questions à traiter »: answers not covered or reported."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.chat.models import Conversation, Feedback, Message
from tests.factories import client_for, make_admin, make_user

pytestmark = pytest.mark.django_db
API = "/api/v1/admin/questions/"


@pytest.fixture
def admin():
    return client_for(make_admin())


def _pair(user, question: str, *, covered: bool, comment: str | None = None):
    conversation = Conversation.objects.create(user=user, title=question)
    Message.objects.create(conversation=conversation, role=Message.USER, text=question)
    answer = Message.objects.create(
        conversation=conversation,
        role=Message.ASSISTANT,
        text=f"answer to {question}",
        covered=covered,
    )
    if comment is not None:
        Feedback.objects.create(message=answer, comment=comment)
    return answer


@pytest.fixture
def rows():
    player = make_user("player@x.be")
    return {
        "fine": _pair(player, "fine?", covered=True),
        "gap": _pair(player, "gap?", covered=False),
        "wrong": _pair(player, "wrong?", covered=True, comment="Faux"),
        "both": _pair(player, "both?", covered=False, comment=""),
    }


def _questions(admin, **params) -> list[str]:
    response = admin.get(API, params)
    assert response.status_code == 200, response.content
    return [row["question"] for row in response.json()["results"]]


def test_only_the_superadmin_sees_the_questions(rows) -> None:
    player = make_user("other@x.be")
    assert client_for(player).get(API).status_code == 403
    assert client_for(make_admin("b@x.be"), mfa=False).get(API).status_code == 403
    gap = rows["gap"].pk
    response = client_for(player).patch(f"{API}{gap}/", {"handled": True})
    assert response.status_code == 403


def test_not_covered_and_reported_answers_are_listed_newest_first(admin, rows) -> None:
    response = admin.get(API)
    assert response.status_code == 200
    body = response.json()["results"]
    assert [row["question"] for row in body] == ["both?", "wrong?", "gap?"]
    both, wrong, gap = body
    assert both["reasons"] == ["not_covered", "feedback"]
    assert wrong["reasons"] == ["feedback"]
    assert wrong["comment"] == "Faux"
    assert gap["reasons"] == ["not_covered"]
    assert gap["comment"] is None
    assert gap["email"] == "player@x.be"
    assert gap["answer"] == "answer to gap?"
    assert gap["id"] == rows["gap"].pk
    assert gap["question_id"] == rows["gap"].pk - 1
    assert gap["handled"] is False
    assert "created_at" in gap


def test_the_reason_filter(admin, rows) -> None:
    assert _questions(admin, reason="not_covered") == ["both?", "gap?"]
    assert _questions(admin, reason="feedback") == ["both?", "wrong?"]
    assert admin.get(API, {"reason": "other"}).status_code == 400


def test_the_handled_filter_and_marking_a_row(admin, rows) -> None:
    response = admin.patch(f"{API}{rows['gap'].pk}/", {"handled": True}, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["handled"] is True
    assert _questions(admin, handled="true") == ["gap?"]
    assert _questions(admin, handled="false") == ["both?", "wrong?"]


def test_marking_a_reported_answer_handles_its_report_too(admin, rows) -> None:
    both = rows["both"]
    admin.patch(f"{API}{both.pk}/", {"handled": True}, format="json")
    assert Feedback.objects.get(message=both).handled is True
    admin.patch(f"{API}{both.pk}/", {"handled": False}, format="json")
    assert Feedback.objects.get(message=both).handled is False


def test_a_report_handled_elsewhere_counts_as_handled(admin, rows) -> None:
    Feedback.objects.filter(message=rows["wrong"]).update(handled=True)
    assert _questions(admin, handled="true") == ["wrong?"]


def test_a_covered_unreported_answer_cannot_be_marked(admin, rows) -> None:
    response = admin.patch(f"{API}{rows['fine'].pk}/", {"handled": True})
    assert response.status_code == 404


def test_the_period_filter(admin, rows) -> None:
    old = timezone.now() - timedelta(days=40)
    Message.objects.filter(pk=rows["gap"].pk).update(created_at=old)
    assert _questions(admin, days=30) == ["both?", "wrong?"]
    assert _questions(admin) == ["both?", "wrong?", "gap?"]


def test_an_answer_citing_unread_articles_is_listed(admin, rows) -> None:
    flagged = rows["fine"]
    Message.objects.filter(pk=flagged.pk).update(unread_citations=["21.3", "Annex 3"])
    [row] = [r for r in admin.get(API).json()["results"] if r["id"] == flagged.pk]
    assert row["reasons"] == ["citation_unread"]
    assert row["unread_citations"] == ["21.3", "Annex 3"]
    assert row["comment"] is None
    assert _questions(admin, reason="citation_unread") == ["fine?"]
    gap = admin.get(API, {"reason": "not_covered"}).json()["results"][-1]
    assert gap["unread_citations"] == []
    # Not a reader's report: the reader sees nothing.
    assert not Feedback.objects.filter(message=flagged).exists()
    response = admin.patch(f"{API}{flagged.pk}/", {"handled": True}, format="json")
    assert response.status_code == 200
    assert _questions(admin, handled="true") == ["fine?"]


def test_the_superadmin_edits_the_comment_of_a_report(admin, rows) -> None:
    wrong = rows["wrong"]
    response = admin.patch(
        f"{API}{wrong.pk}/", {"comment": "  Penalty case missing.  "}, format="json"
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["comment"] == "Penalty case missing."
    # The state is left as it was.
    assert body["handled"] is False
    report = Feedback.objects.get(message=wrong)
    assert (report.comment, report.handled) == ("Penalty case missing.", False)
    # Emptied: a report without a comment.
    response = admin.patch(f"{API}{wrong.pk}/", {"comment": ""}, format="json")
    assert response.status_code == 200, response.content
    assert Feedback.objects.get(message=wrong).comment == ""


def test_the_comment_and_the_state_together(admin, rows) -> None:
    both = rows["both"]
    response = admin.patch(
        f"{API}{both.pk}/", {"comment": "Seen", "handled": True}, format="json"
    )
    assert response.status_code == 200, response.content
    assert (response.json()["comment"], response.json()["handled"]) == ("Seen", True)
    report = Feedback.objects.get(message=both)
    assert (report.comment, report.handled) == ("Seen", True)


def test_no_comment_on_an_answer_nobody_reported(admin, rows) -> None:
    gap = rows["gap"]
    response = admin.patch(f"{API}{gap.pk}/", {"comment": "x"}, format="json")
    assert response.status_code == 400
    assert response.json()["code"] == "not_reported"
    assert not Feedback.objects.filter(message=gap).exists()
    assert Message.objects.get(pk=gap.pk).handled is False


def test_the_comment_is_checked(admin, rows) -> None:
    wrong = rows["wrong"]
    too_long = admin.patch(f"{API}{wrong.pk}/", {"comment": "x" * 2001}, format="json")
    assert too_long.status_code == 400
    null = admin.patch(f"{API}{wrong.pk}/", {"comment": None}, format="json")
    assert null.status_code == 400
    assert Feedback.objects.get(message=wrong).comment == "Faux"
    player = client_for(make_user("other@x.be"))
    response = player.patch(f"{API}{wrong.pk}/", {"comment": "x"}, format="json")
    assert response.status_code == 403
    assert Feedback.objects.get(message=wrong).comment == "Faux"
