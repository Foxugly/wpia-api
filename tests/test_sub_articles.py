"""The points of a rule (2.2.2.1…) are read, searched and cited with it, unless
the superadmin dissociates them; and included again."""

from __future__ import annotations

import pytest

from apps.chat.passages import passages
from apps.rules.models import RuleSource
from apps.rules.services import activate, import_rules, set_included
from apps.rules.tree import whole_text
from apps.search.models import Chunk
from apps.search.search import search
from tests.factories import client_for, make_admin, make_user
from tests.test_ingestion import fake  # noqa: F401
from tests.test_rules_parser import FOLDED

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("fake")]
API = "/api/v1/"
WHOLE = (
    "Each start list must include:\n"
    "2.2.2.1 twelve field players;\n"
    "2.2.2.2 one goalkeeper,\n"
    "with a cap.\n"
    "2.2.2.2.1 A red cap."
)


@pytest.fixture
def version():
    source = RuleSource.objects.create(slug="wa", name="World Aquatics")
    out = import_rules(
        source, edition="2030", language="en", data=FOLDED.encode(), name="x.md"
    ).version
    activate(out)
    return out


def art(version, number):
    return version.articles.get(number=number)


def chunk_texts(article) -> str:
    return "\n".join(article.chunks.values_list("text", flat=True))


def test_a_rule_is_written_with_its_included_points(version) -> None:
    assert whole_text(art(version, "2.2.2")) == WHOLE
    assert not Chunk.objects.filter(article__included=True).exists()
    assert "A red cap." in chunk_texts(art(version, "2.2.2"))


def test_claude_reads_and_cites_the_rule_with_its_points(version) -> None:
    [passage] = passages(search("goalkeeper cap", limit=1))
    blocks = {b.article.number: b for b in passage.blocks}
    assert "twelve field players" in blocks["2.2.2"].text
    assert "A red cap." in blocks["2.2.2"].text
    assert not {"2.2.2.1", "2.2.2.2", "2.2.2.2.1"} & set(blocks)


def test_a_point_named_in_the_question_finds_its_rule(version) -> None:
    hits = search("2.2.2.1", limit=3)
    assert hits[0].article.number == "2.2.2"


def test_a_dissociated_point_is_a_rule_of_its_own(version) -> None:
    set_included(art(version, "2.2.2.2"), False)
    rule, point = art(version, "2.2.2"), art(version, "2.2.2.2")
    assert whole_text(rule) == (
        "Each start list must include:\n2.2.2.1 twelve field players;"
    )
    assert whole_text(point) == "one goalkeeper,\nwith a cap.\n2.2.2.2.1 A red cap."
    assert "goalkeeper" not in chunk_texts(rule)
    assert "A red cap." in chunk_texts(point)
    assert not point.chunks.filter(embedding=None).exists()
    set_included(point, True)
    assert whole_text(art(version, "2.2.2")) == WHOLE
    assert not art(version, "2.2.2.2").chunks.exists()


def test_a_rule_without_parent_cannot_be_included(version) -> None:
    from apps.api.errors import ServiceError

    with pytest.raises(ServiceError) as exc:
        set_included(art(version, "2"), True)
    assert exc.value.code == "article_without_parent"


def test_a_new_import_keeps_the_choice_of_the_admin(version) -> None:
    set_included(art(version, "2.2.2.2"), False)
    version.active = False
    version.save()
    import_rules(
        version.source,
        edition="2030",
        language="en",
        data=FOLDED.encode(),
        name="x.md",
        force=True,
    )
    assert art(version, "2.2.2.2").included is False
    assert art(version, "2.2.2.1").included is True


def test_the_article_page_lists_its_points(version) -> None:
    api = client_for(make_user("u@x.be"))
    body = api.get(f"{API}articles/{art(version, '2.2.2').pk}/").json()
    assert body["text"] == "Each start list must include:"
    assert [(c["number"], c["included"]) for c in body["children"]] == [
        ("2.2.2.1", True),
        ("2.2.2.2", True),
    ]
    assert body["children"][1]["text"] == (
        "one goalkeeper,\nwith a cap.\n2.2.2.2.1 A red cap."
    )


def test_the_rulebook_shows_a_rule_with_its_points(version) -> None:
    api = client_for(make_user("u@x.be"))
    body = api.get(f"{API}rules/{version.pk}/").json()
    by = {a["number"]: a for a in body["articles"]}
    assert "2.2.2.1" not in by
    assert by["2.2.2"]["text"] == WHOLE


def test_only_the_superadmin_includes_or_dissociates(version) -> None:
    point = art(version, "2.2.2.2")
    url = f"{API}admin/articles/{point.pk}/"
    user = client_for(make_user("u@x.be"))
    assert user.patch(url, {"included": False}, format="json").status_code == 403
    admin = client_for(make_admin())
    response = admin.patch(url, {"included": False}, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["included"] is False
    point.refresh_from_db()
    assert point.included is False
