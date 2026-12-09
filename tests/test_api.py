"""The HTTP API: asking, reading the rules, administering."""

from __future__ import annotations

import io
import json
from datetime import timedelta
from typing import Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.signals import request_finished
from django.db import close_old_connections
from django.utils import timezone
from rest_framework.test import APIClient

from apps.api.errors import ServiceError
from apps.chat.models import Conversation, Feedback, Message, MessageCitation
from apps.rules.models import Interpretation, RuleSource, RuleVersion
from apps.search.models import Chunk, GlossaryTerm
from tests.factories import client_for, make_admin, make_user
from tests.test_answer import RULES, claude, version  # noqa: F401

pytestmark = pytest.mark.django_db
API = "/api/v1/"


@pytest.fixture
def user():
    return make_user("u@x.be")


@pytest.fixture
def api(user):
    return client_for(user)


@pytest.fixture
def admin():
    return client_for(make_admin())


def events(response: Any) -> list[tuple[str, Any]]:
    out = []
    for frame in b"".join(response.streaming_content).decode().split("\n\n"):
        if frame:
            kind, data = frame.split("\n")
            out.append((kind.removeprefix("event: "), json.loads(data[6:])))
    return out


def ask(api: APIClient, question="splashes", **kw: Any) -> list[tuple[str, Any]]:
    response = api.post(f"{API}ask/", {"question": question, **kw}, format="json")
    assert response.status_code == 200, response.content
    return events(response)


@pytest.mark.parametrize(
    "path",
    [
        "conversations/", "conversations/1/", "rules/", "rules/1/", "articles/1/",
        "rules/search/?q=x", "admin/versions/", "admin/glossary/",
    ],
)  # fmt: skip
def test_everything_needs_an_account(path) -> None:
    assert APIClient().get(API + path).status_code == 401


def test_asking_needs_an_account(claude) -> None:  # noqa: F811
    assert APIClient().post(f"{API}ask/", {"question": "x"}).status_code == 401
    assert not claude.calls


@pytest.mark.parametrize(
    "path",
    ["sources", "versions", "interpretations", "glossary", "feedback", "users"],
)
def test_administration_is_for_the_superadmin_with_the_second_factor(api, path) -> None:
    assert api.get(f"{API}admin/{path}/").status_code == 403
    response = client_for(make_admin(), mfa=False).get(f"{API}admin/{path}/")
    assert response.json()["code"] == "mfa_required"


def test_a_question_streams_then_gives_the_whole_message(api, version) -> None:  # noqa: F811
    response = api.post(f"{API}ask/", {"question": "splashes"}, format="json")
    assert response["Content-Type"] == "text/event-stream"
    assert response["X-Accel-Buffering"] == "no"
    got = events(response)
    assert [k for k, _ in got] == ["start", "delta", "delta", "done"]
    message = got[-1][1]["message"]
    assert (message["text"], message["covered"]) == ("Oui. [1]", True)
    assert message["citations"][0]["label"].startswith("World Aquatics 2030")
    conversation = api.get(f"{API}conversations/{got[0][1]['conversation']}/").json()
    assert conversation["title"] == "splashes"
    assert [m["role"] for m in conversation["messages"]] == ["user", "assistant"]
    assert conversation["messages"][1] == message


def test_a_question_continues_a_conversation(api, version) -> None:  # noqa: F811
    pk = ask(api)[0][1]["conversation"]
    assert ask(api, "kicks", conversation=pk)[0][1]["conversation"] == pk
    assert len(api.get(f"{API}conversations/{pk}/").json()["messages"]) == 4


@pytest.mark.parametrize("question", ["", "   ", "x" * 1001, None])
def test_a_bad_question_is_refused(api, question) -> None:
    response = api.post(f"{API}ask/", {"question": question}, format="json")
    assert response.status_code == 400 and not Conversation.objects.exists()


def test_questions_are_limited_per_user(api, version, settings) -> None:  # noqa: F811
    from rest_framework.settings import api_settings

    rates = {**settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"], "ask": "1/day"}
    settings.REST_FRAMEWORK = {
        **settings.REST_FRAMEWORK,
        "DEFAULT_THROTTLE_RATES": rates,
    }
    assert api_settings.DEFAULT_THROTTLE_RATES["ask"] == "1/day"
    ask(api)
    response = api.post(f"{API}ask/", {"question": "x"}, format="json")
    assert (response.status_code, response.json()["code"]) == (429, "throttled")
    ask(client_for(make_user("other@x.be")))


def test_conversations_are_private(api, version) -> None:  # noqa: F811
    done = ask(api)
    pk, message = done[0][1]["conversation"], done[-1][1]["message"]["id"]
    other = client_for(make_admin())
    assert other.get(f"{API}conversations/").json()["results"] == []
    assert other.get(f"{API}conversations/{pk}/").status_code == 404
    assert other.delete(f"{API}conversations/{pk}/").status_code == 404
    body = {"question": "x", "conversation": pk}
    assert other.post(f"{API}ask/", body, format="json").status_code == 404
    assert other.post(f"{API}feedback/", {"message": message}).status_code == 404
    assert Message.objects.count() == 2


def test_a_conversation_can_be_deleted(api, version) -> None:  # noqa: F811
    pk = ask(api)[0][1]["conversation"]
    assert [c["id"] for c in api.get(f"{API}conversations/").json()["results"]] == [pk]
    assert api.delete(f"{API}conversations/{pk}/").status_code == 204
    assert not Message.objects.exists()


def test_old_conversations_are_purged(user) -> None:
    old, _recent = (Conversation.objects.create(user=user) for _ in range(2))
    Conversation.objects.filter(pk=old.pk).update(
        updated_at=timezone.now() - timedelta(days=181)
    )
    out = io.StringIO()
    call_command("purge_conversations", stdout=out)
    assert "1 conversation" in out.getvalue()
    assert list(Conversation.objects.all()) == [_recent]


def test_a_wrong_answer_reaches_the_administrator(api, admin, version) -> None:  # noqa: F811
    ask(api, "kicks")
    done = ask(api, "splashes")
    message = done[-1][1]["message"]["id"]
    for comment in ("Faux", "Vraiment faux"):
        body = {"message": message, "comment": comment}
        assert api.post(f"{API}feedback/", body, format="json").status_code == 204
    [row] = admin.get(f"{API}admin/feedback/").json()["results"]
    assert (row["question"], row["comment"]) == ("splashes", "Vraiment faux")
    assert (row["email"], row["handled"]) == ("u@x.be", False)
    body = {"handled": True, "comment": "x", "email": "y@x.be"}
    admin.patch(f"{API}admin/feedback/{row['id']}/", body, format="json")
    feedback = Feedback.objects.get()
    assert (feedback.handled, feedback.comment) == (True, "Vraiment faux")


def test_a_question_cannot_be_reported(api, user) -> None:
    conversation = Conversation.objects.create(user=user)
    message = Message.objects.create(conversation=conversation, role="user", text="q")
    assert api.post(f"{API}feedback/", {"message": message.pk}).status_code == 404


def test_reading_the_rules_in_force(api, version) -> None:  # noqa: F811
    [listed] = api.get(f"{API}rules/").json()
    assert (listed["source"], listed["edition"]) == ("World Aquatics", "2030")
    articles = api.get(f"{API}rules/{version.pk}/").json()["articles"]
    assert [a["number"] for a in articles][:3] == ["1", "1.1", "1.1.1"]
    assert articles[2]["parent"] == articles[1]["id"]
    Interpretation.objects.create(
        article_id=articles[2]["id"], title="Case 7", text="Really white."
    )
    detail = api.get(f"{API}articles/{articles[2]['id']}/").json()
    assert detail["text"] == "white; and"
    assert detail["version"]["edition"] == "2030"
    assert detail["interpretations"][0]["title"] == "Case 7"


def test_an_old_version_is_hidden_but_its_cited_articles_stay(
    api,
    user,
    version,  # noqa: F811
) -> None:  # noqa: F811
    RuleVersion.objects.update(active=False)
    assert api.get(f"{API}rules/").json() == []
    assert api.get(f"{API}rules/{version.pk}/").status_code == 404
    article = version.articles.first()
    url = f"{API}articles/{article.pk}/"
    assert api.get(url).status_code == 404  # an import nobody activated, perhaps
    conversation = Conversation.objects.create(user=user)
    message = Message.objects.create(
        conversation=conversation, role="assistant", text="a"
    )
    MessageCitation.objects.create(message=message, article=article, position=1)
    body = api.get(url).json()
    assert body["version"]["active"] is False
    assert (body["previous"], body["next"]) == (None, None)  # would be hidden
    other = client_for(make_user("other@x.be"))
    assert other.get(url).status_code == 404


def test_searching_the_rules(api, version) -> None:  # noqa: F811
    hit = api.get(f"{API}rules/search/", {"q": "splashes"}).json()[0]
    assert (hit["number"], hit["text"]) == ("2.1", "A player who splashes is excluded.")
    assert hit["article"] == version.articles.get(number="2.1").pk
    assert api.get(f"{API}rules/search/").json() == []


def upload(admin: APIClient, source: RuleSource, text=RULES, **kw: Any) -> Any:
    file = SimpleUploadedFile("rules.md", text.encode())
    body = {"file": file, "source": source.pk, "edition": "2031", "language": "en"}
    return admin.post(f"{API}admin/versions/", {**body, **kw}, format="multipart")


def test_importing_then_activating_a_version(admin, version) -> None:  # noqa: F811
    response = upload(admin, version.source)
    assert response.status_code == 201, response.content
    new = response.json()
    assert (new["active"], new["articles"], new["missing_embeddings"]) == (False, 7, 0)
    url = f"{API}admin/versions/{new['id']}/"
    assert admin.patch(url, {"active": True}, format="json").json()["active"] is True
    version.refresh_from_db()
    assert version.active is False
    assert admin.delete(url).json()["code"] == "version_active"
    admin.patch(url, {"active": False}, format="json")
    assert admin.delete(url).status_code == 204
    assert list(RuleVersion.objects.all()) == [version]


def test_embeddings_can_be_started_again(admin, version, monkeypatch) -> None:  # noqa: F811
    def down(*_a: Any, **_kw: Any) -> None:
        raise ServiceError("ai_unavailable", "x", 502)

    with monkeypatch.context() as patch:
        patch.setattr("apps.rules.services.embed", down)
        new = upload(admin, version.source, RULES.replace("kicks", "bites")).json()
    assert new["missing_embeddings"] == 7
    url = f"{API}admin/versions/{new['id']}/"
    response = admin.patch(url, {"active": True}, format="json")
    assert response.json()["code"] == "embeddings_missing"
    response = admin.post(f"{url}embed/")
    assert (response.status_code, response.json()["missing_embeddings"]) == (202, 0)


@pytest.mark.parametrize(
    ("extra", "status"),
    [
        ({"text": "nothing numbered"}, 400),
        ({"language": "de"}, 400),
        ({"valid_from": "2031-02-01", "valid_to": "2031-01-01"}, 400),
        ({"edition": "2030", "text": RULES + "\nmore"}, 400),
    ],
)
def test_a_bad_import_is_refused(admin, version, extra, status) -> None:  # noqa: F811
    assert upload(admin, version.source, **extra).status_code == status
    assert RuleVersion.objects.count() == 1


def test_previewing_an_import_writes_nothing(admin) -> None:
    file = SimpleUploadedFile("rules.md", f"Intro\n\n{RULES}\n2.4 End.".encode())
    got = admin.post(f"{API}admin/versions/preview/", {"file": file}).json()
    assert got["articles"][0] == {"number": "1", "title": "THE FIELD", "text": ""}
    assert got["preamble"][0] == "Intro" and "before 2.4" in got["warnings"][0]
    assert not RuleVersion.objects.exists()


def test_sources(admin) -> None:
    body = {"name": "FRBN", "slug": "frbn", "priority": 10}
    pk = admin.post(f"{API}admin/sources/", body, format="json").json()["id"]
    assert admin.post(f"{API}admin/sources/", body, format="json").status_code == 400
    url = f"{API}admin/sources/{pk}/"
    assert admin.patch(url, {"priority": 5}, format="json").json()["priority"] == 5
    assert admin.delete(url).status_code == 405


def test_interpretations_are_searchable_at_once(admin, api, version) -> None:  # noqa: F811
    article = version.articles.get(number="2.1")
    body = {"article": article.pk, "title": "Case 7", "text": "Juggling."}
    response = admin.post(f"{API}admin/interpretations/", body, format="json")
    assert response.status_code == 201, response.content
    assert api.get(f"{API}rules/search/", {"q": "juggling"}).json()[0]["number"] == (
        "2.1"
    )
    url = f"{API}admin/interpretations/{response.json()['id']}/"
    admin.patch(url, {"text": "Dancing."}, format="json")
    assert api.get(f"{API}rules/search/", {"q": "dancing"}).json()
    admin.delete(url)
    assert not Chunk.objects.filter(interpretation__isnull=False).exists()


def test_the_glossary(admin) -> None:
    body = {"term_fr": "Temps mort", "terms_en": ["timeout"]}
    url = f"{API}admin/glossary/"
    pk = admin.post(url, body, format="json").json()["id"]
    twin = {**body, "term_fr": "temps MORT"}
    assert admin.post(url, twin, format="json").status_code == 400
    patch = {"term_fr": "temps mort", "active": False}
    assert admin.patch(f"{url}{pk}/", patch, format="json").status_code == 200
    assert GlossaryTerm.objects.get().active is False
    assert admin.delete(f"{url}{pk}/").status_code == 204


def test_a_user_asks_two_questions_at_once_at_most(api, version) -> None:  # noqa: F811
    def post(client: APIClient) -> Any:
        return client.post(f"{API}ask/", {"question": "splashes"}, format="json")

    running = [post(api) for _ in range(2)]
    refused = post(api)
    assert (refused.status_code, refused.json()["code"]) == (429, "too_many_asks")
    assert post(client_for(make_user("other@x.be"))).status_code == 200
    events(running[0])
    # Never read: the reader left at once (as the test client closes a response).
    request_finished.disconnect(close_old_connections)
    running[1].close()
    request_finished.connect(close_old_connections)
    assert post(api).status_code == 200
    assert post(api).status_code == 200


def test_a_reused_answer_still_counts_against_the_quota(api, version, claude) -> None:  # noqa: F811
    ask(api)
    got = ask(api, "Splashes!")
    assert got[-1][1]["message"]["text"] == "Oui. [1]"
    assert len(claude.calls) == 1
    assert api.get(f"{API}usage/").json()["used"] == 2


def test_a_citation_links_to_the_rule_it_is_read_in(api, user, version) -> None:  # noqa: F811
    from apps.rules.services import set_included

    rule = version.articles.get(number="1.1")
    point = version.articles.get(number="1.1.1")
    note = Interpretation.objects.create(article=point, title="Case", text="t")
    conversation = Conversation.objects.create(user=user)
    message = Message.objects.create(
        conversation=conversation, role="assistant", text="a [1][2]"
    )
    MessageCitation.objects.create(message=message, article=point, position=1)
    MessageCitation.objects.create(message=message, interpretation=note, position=2)
    # Cited as an article of its own, now read within its rule.
    set_included(point, True)
    RuleVersion.objects.update(active=False)
    shown = api.get(f"{API}conversations/{conversation.pk}/").json()
    links = [c["link"] for c in shown["messages"][0]["citations"]]
    assert links == [rule.pk, rule.pk]
    assert api.get(f"{API}articles/{rule.pk}/").status_code == 200
    # Nothing else of that old version, nor anything once it is not ready.
    other = version.articles.get(number="2.1")
    assert api.get(f"{API}articles/{other.pk}/").status_code == 404
    assert (
        client_for(make_user("x@x.be")).get(f"{API}articles/{rule.pk}/").status_code
        == 404
    )
    RuleVersion.objects.update(state=RuleVersion.IMPORTING)
    assert api.get(f"{API}articles/{rule.pk}/").status_code == 404
    assert api.get(f"{API}articles/{point.pk}/").status_code == 404
