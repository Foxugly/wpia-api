"""An interpretation is about one or several articles of the same version."""

from __future__ import annotations

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from apps.api.errors import ServiceError
from apps.chat import answer
from apps.chat.models import Conversation, Message, MessageCitation
from apps.chat.passages import passages
from apps.rules.models import Interpretation, RuleSource
from apps.rules.services import delete_version, import_rules, save_interpretation
from apps.search.models import Chunk
from apps.search.search import Hit, search
from tests.factories import client_for, make_admin, make_user
from tests.test_answer import RULES, claude, version  # noqa: F401

pytestmark = pytest.mark.django_db
API = "/api/v1/"
URL = f"{API}admin/interpretations/"


@pytest.fixture
def admin():
    return client_for(make_admin())


def _articles(version, *numbers):  # noqa: F811
    return [version.articles.get(number=n) for n in numbers]


def _other_version():
    source = RuleSource.objects.create(slug="frbn", name="FRBN")
    return import_rules(
        source, edition="2031", language="fr", data=RULES.encode(), name="y.md"
    ).version


def test_created_on_several_articles(admin, version) -> None:  # noqa: F811
    first, second = _articles(version, "2.1", "2.2")
    body = {"articles": [second.pk, first.pk], "title": "Case 7", "text": "Juggling."}
    response = admin.post(URL, body, format="json")
    assert response.status_code == 201, response.content
    out = response.json()
    assert sorted(out["articles"]) == sorted([first.pk, second.pk])
    # In the rulebook's order.
    assert [a["number"] for a in out["article_links"]] == ["2.1", "2.2"]
    assert out["article_links"][0] == {"id": first.pk, "number": "2.1", "title": ""}
    assert out["version"] == version.pk
    assert out["version_label"] == str(version)
    note = Interpretation.objects.get()
    assert note.version == version
    assert set(first.interpretations.all()) == set(second.interpretations.all())
    listed = admin.get(URL).json()["results"][0]
    assert [a["number"] for a in listed["article_links"]] == ["2.1", "2.2"]


def test_its_articles_can_change(admin, version) -> None:  # noqa: F811
    first, second = _articles(version, "2.1", "2.2")
    body = {"articles": [first.pk], "title": "Case 7", "text": "Juggling."}
    pk = admin.post(URL, body, format="json").json()["id"]
    response = admin.patch(f"{URL}{pk}/", {"articles": [second.pk]}, format="json")
    assert response.status_code == 200, response.content
    assert [a["number"] for a in response.json()["article_links"]] == ["2.2"]
    assert not first.interpretations.exists()
    # The search reads the new heading.
    assert "2.2" in Chunk.objects.get(interpretation=pk).text
    # A patch of the text alone keeps them.
    admin.patch(f"{URL}{pk}/", {"text": "Dancing."}, format="json")
    assert list(Interpretation.objects.get().articles.all()) == [second]


def test_at_least_one_article(admin, version) -> None:  # noqa: F811
    body = {"articles": [], "title": "Case 7", "text": "Juggling."}
    response = admin.post(URL, body, format="json")
    assert response.status_code == 400
    assert response.json()["code"] == "interpretation_without_article"
    assert not Interpretation.objects.exists()


def test_all_in_the_same_version(admin, version) -> None:  # noqa: F811
    other = _other_version()
    mine = version.articles.get(number="2.1")
    theirs = other.articles.get(number="2.1")
    body = {"articles": [mine.pk, theirs.pk], "title": "Case 7", "text": "J."}
    response = admin.post(URL, body, format="json")
    assert response.status_code == 400
    assert response.json()["code"] == "interpretation_versions_mixed"
    assert not Interpretation.objects.exists()
    with pytest.raises(ServiceError):
        save_interpretation(Interpretation(title="t", text="t"), [mine, theirs])


def test_an_included_point_stands_for_its_rule(version) -> None:  # noqa: F811
    from apps.rules.services import set_included

    rule, point = _articles(version, "1.1", "1.1.1")
    set_included(point, True)
    note = save_interpretation(Interpretation(title="t", text="t"), [point, rule])
    assert list(note.articles.all()) == [rule]


def test_found_once_and_cited_on_its_first_article(version) -> None:  # noqa: F811
    first, second = _articles(version, "2.1", "2.2")
    save_interpretation(
        Interpretation(title="Case 7", text="Juggling."), [second, first]
    )
    hits = [h for h in search("juggling") if h.interpretation]
    assert len(hits) == 1
    assert hits[0].number == "2.1"
    assert hits[0].numbers == ["2.1", "2.2"]


def test_read_after_each_article_but_sent_once(version) -> None:  # noqa: F811
    first, second = _articles(version, "2.1", "2.2")
    note = save_interpretation(
        Interpretation(title="Case 7", text="Juggling."), [first, second]
    )
    out = passages([Hit(version, 1, first), Hit(version, 1, second)])
    blocks = [b for p in out for b in p.blocks]
    notes = [b for b in blocks if b.interpretation]
    assert [(b.interpretation, b.article) for b in notes] == [(note, first)]
    assert (
        blocks.index(notes[0])
        == blocks.index(
            next(b for b in blocks if b.article == first and not b.interpretation)
        )
        + 1
    )


def test_a_new_link_needs_a_new_answer(version) -> None:  # noqa: F811
    first, second = _articles(version, "2.1", "2.2")
    note = save_interpretation(Interpretation(title="Case 7", text="J."), [first])
    before = answer.reuse_key("splashes")
    save_interpretation(note, [first, second])
    assert answer.reuse_key("splashes") != before


def test_the_article_page_lists_it_on_each_article(version) -> None:  # noqa: F811
    first, second = _articles(version, "2.1", "2.2")
    save_interpretation(Interpretation(title="Case 7", text="J."), [first, second])
    api = client_for(make_user("u@x.be"))
    for article in (first, second):
        detail = api.get(f"{API}articles/{article.pk}/").json()
        assert [i["title"] for i in detail["interpretations"]] == ["Case 7"]


def test_a_citation_links_to_its_first_article(version) -> None:  # noqa: F811
    first, second = _articles(version, "2.1", "2.2")
    note = save_interpretation(
        Interpretation(title="Case 7", text="J."), [second, first]
    )
    user = make_user("u@x.be")
    conversation = Conversation.objects.create(user=user)
    message = Message.objects.create(
        conversation=conversation, role="assistant", text="a [1]"
    )
    MessageCitation.objects.create(message=message, interpretation=note, position=1)
    shown = client_for(user).get(f"{API}conversations/{conversation.pk}/").json()
    assert shown["messages"][0]["citations"][0]["link"] == first.pk


def test_a_reimport_keeps_or_refuses_by_number(version) -> None:  # noqa: F811
    first, second = _articles(version, "2.1", "2.2")
    note = save_interpretation(
        Interpretation(title="Case 7", text="J."), [first, second]
    )
    source = version.source
    version.active = False
    version.save()

    def again(text: str) -> None:
        import_rules(
            source, edition="2030", language="en", data=text.encode(), name="x.md"
        )

    again(RULES.replace("is excluded", "is out"))
    assert set(note.articles.values_list("number", flat=True)) == {"2.1", "2.2"}
    with pytest.raises(ServiceError) as err:
        again(RULES.replace("2.2 A player who kicks is sent off.\n", ""))
    assert err.value.code == "interpretations_lost"
    assert "2.2" in err.value.detail
    assert note.articles.count() == 2


def test_deleting_the_version_deletes_them(version) -> None:  # noqa: F811
    first, second = _articles(version, "2.1", "2.2")
    save_interpretation(Interpretation(title="Case 7", text="J."), [first, second])
    version.active = False
    version.save()
    delete_version(version)
    assert not Interpretation.objects.exists()
    assert not Chunk.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_the_migration_keeps_each_link() -> None:
    executor = MigrationExecutor(connection)
    old = [("rules", "0003_embedding_job")]
    new = executor.loader.graph.leaf_nodes("rules")
    executor.migrate(old)
    apps = executor.loader.project_state(old).apps
    source = apps.get_model("rules", "RuleSource").objects.create(slug="s", name="S")
    old_version = apps.get_model("rules", "RuleVersion").objects.create(
        source=source, edition="E", language="en"
    )
    article = apps.get_model("rules", "RuleArticle").objects.create(
        version=old_version, number="2.1", position=1, text="t"
    )
    old_note = apps.get_model("rules", "Interpretation").objects.create(
        article=article, title="Case", text="t"
    )
    executor = MigrationExecutor(connection)
    executor.migrate(new)
    apps = executor.loader.project_state(new).apps
    note = apps.get_model("rules", "Interpretation").objects.get(pk=old_note.pk)
    assert note.version_id == old_version.pk
    assert list(note.articles.values_list("pk", flat=True)) == [article.pk]
    # And back.
    executor = MigrationExecutor(connection)
    executor.migrate(old)
    apps = executor.loader.project_state(old).apps
    back = apps.get_model("rules", "Interpretation").objects.get(pk=old_note.pk)
    assert back.article_id == article.pk
    executor = MigrationExecutor(connection)
    executor.migrate(new)
