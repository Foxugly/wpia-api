"""Help to carry an interpretation over (invented texts, fake vectors, fake Claude):
articles moved or renumbered, article numbers quoted in its text, Claude's update."""

from __future__ import annotations

import json
import math

import pytest
from django.conf import settings

from apps.ai.models import AIUsage
from apps.rules.carry import references
from apps.rules.models import Interpretation
from apps.rules.services import activate, import_rules, save_interpretation
from apps.search.models import EMBEDDING_DIMENSIONS, Chunk
from tests.factories import client_for, make_admin, make_user
from tests.test_answer import RULES, claude, version  # noqa: F401

pytestmark = pytest.mark.django_db
URL = "/api/v1/admin/interpretations/"
#: The next edition: 2.1 reworded a little, 2.2 moved to 2.4 (reworded), a new 2.3.
MOVED = RULES.replace("is excluded", "is excluded for 20 seconds").replace(
    "2.2 A player who kicks is sent off.\n",
    "2.3 A player who bites is sent off.\n\n2.4 A player who kicks an opponent "
    "is sent off.\n",
)
#: 2.2 kept its number, but its text is another rule now; the kick moved to 2.4.
REWRITTEN = RULES.replace(
    "2.2 A player who kicks is sent off.\n",
    "2.2 The referee may stop the game at any time for any reason.\n\n"
    "2.4 A player who kicks an opponent is sent off.\n",
)


@pytest.fixture
def admin():
    return client_for(make_admin())


def _note(version, *numbers, **fields):  # noqa: F811
    articles = [version.articles.get(number=n) for n in numbers]
    fields.setdefault("title", "Case 7")
    fields.setdefault("text", "Juggling.")
    return save_interpretation(Interpretation(**fields), articles)


def _axis(i: int, weight: float = 1.0, j: int | None = None) -> list[float]:
    """A unit vector on axis i, or `weight` on i and the rest on j."""
    rest = math.sqrt(max(0.0, 1 - weight * weight))
    return [
        weight if k == i else (rest if k == j else 0.0)
        for k in range(EMBEDDING_DIMENSIONS)
    ]


def _vectors(version, **by_number):  # noqa: F811
    """Each article of the version far from all the others, but those given."""
    for i, article in enumerate(version.articles.order_by("position")):
        vector = by_number.get(article.number.replace(".", "_"), _axis(100 + i))
        Chunk.objects.filter(article=article).update(
            embedding=vector, embedding_model=settings.VOYAGE_MODEL
        )


def _next(version, text=MOVED):  # noqa: F811
    out = import_rules(
        version.source, edition="2034", language="en", data=text.encode(), name="y.md"
    ).version
    activate(out)
    return out


def _pairs(admin, note):
    out = admin.get(f"{URL}{note.pk}/carry/")
    assert out.status_code == 200, out.content
    return {p["number"]: p for p in out.json()["articles"]}, out.json()


# --- Articles moved or renumbered -------------------------------------------


def test_a_missing_article_is_matched_by_meaning(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.2")
    new = _next(version)
    _vectors(version, **{"2_2": _axis(1)})
    _vectors(new, **{"2_4": _axis(1, 0.95, 2), "2_3": _axis(1, 0.6, 3)})
    pair = _pairs(admin, note)[0]["2.2"]
    assert pair["new"] is None
    found = [(s["number"], round(s["similarity"], 2)) for s in pair["suggestions"]]
    # The closest first; far ones are not proposed.
    assert found == [("2.4", 0.95), ("2.3", 0.6)]
    moved = new.articles.get(number="2.4")
    assert pair["suggestions"][0]["id"] == moved.pk
    assert (
        pair["suggestions"][0]["text"] == "A player who kicks an opponent is sent off."
    )
    # Close enough: ticked from the start.
    assert pair["choice"] == moved.pk


def test_a_weak_match_is_proposed_not_ticked(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.2")
    new = _next(version)
    _vectors(version, **{"2_2": _axis(1)})
    _vectors(new, **{"2_4": _axis(1, 0.6, 2)})
    pair = _pairs(admin, note)[0]["2.2"]
    assert [s["number"] for s in pair["suggestions"]] == ["2.4"]
    assert pair["choice"] is None


def test_a_slightly_changed_article_keeps_its_number(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    new = _next(version)
    _vectors(version, **{"2_1": _axis(1)})
    _vectors(new, **{"2_4": _axis(1)})
    pair = _pairs(admin, note)[0]["2.1"]
    assert pair["changed"] is True
    assert pair["suggestions"] == []
    assert pair["choice"] == new.articles.get(number="2.1").pk


def test_a_rewritten_article_gets_suggestions_but_keeps_its_number_ticked(
    admin,
    version,  # noqa: F811
) -> None:
    note = _note(version, "2.2")
    new = _next(version, REWRITTEN)
    _vectors(version, **{"2_2": _axis(1)})
    _vectors(new, **{"2_4": _axis(1, 0.9, 2)})
    pair = _pairs(admin, note)[0]["2.2"]
    assert pair["new"]["number"] == "2.2"
    assert [s["number"] for s in pair["suggestions"]] == ["2.4"]
    assert pair["choice"] == new.articles.get(number="2.2").pk


def test_an_unchanged_article_needs_no_suggestion(admin, version) -> None:  # noqa: F811
    note = _note(version, "1.1")
    new = _next(version)
    _vectors(version)
    _vectors(new)
    pair = _pairs(admin, note)[0]["1.1"]
    assert pair["changed"] is False
    assert pair["suggestions"] == []
    assert pair["choice"] == new.articles.get(number="1.1").pk


def test_without_vectors_nothing_is_proposed(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.2")
    new = _next(version)
    _vectors(new, **{"2_4": _axis(1)})
    Chunk.objects.filter(article__version=version).update(embedding=None)
    pair = _pairs(admin, note)[0]["2.2"]
    assert pair["suggestions"] == []
    assert pair["choice"] is None
    # Vectors of another model do not compare.
    _vectors(version, **{"2_2": _axis(1)})
    Chunk.objects.filter(article__version=version).update(embedding_model="other")
    assert _pairs(admin, note)[0]["2.2"]["suggestions"] == []


# --- Article numbers quoted in the text --------------------------------------


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("See article 16.3.2.", ["16.3.2"]),
        ("Voir l'art. 16.3.2 et l'article 5.", ["16.3.2", "5"]),
        ("Zie artikel 21.3, regel 4.", ["21.3", "4"]),
        ("Under rule 7.1 and rules 7.2, 7.3 and 7.4.", ["7.1", "7.2", "7.3", "7.4"]),
        ("Articles 16.3 et 16.4 s'appliquent.", ["16.3", "16.4"]),
        ("Comme le prévoit 16.3.2, le joueur sort.", ["16.3.2"]),
        ("Le match commence à 12.30 h.", []),
        ("Score 4.3 à la mi-temps, à 2.5 m du but.", []),
        ("Fin à 10.15, après 3.20 min.", []),
        ("Version 1.2.3.4.5.6.7.8.9.10 du logiciel.", []),
        ("Score 3.2.1 h", []),
    ],
)
def test_article_numbers_are_found_in_a_text(text, numbers) -> None:
    assert references(text) == numbers


def test_its_own_numbers_count_without_the_word_article() -> None:
    assert references("Dans le cas 2.1, le joueur sort.", own={"2.1"}) == ["2.1"]
    assert references("Dans le cas 2.1, le joueur sort.") == []


def test_the_references_are_mapped_to_the_new_edition(admin, version) -> None:  # noqa: F811
    note = _note(
        version,
        "2.2",
        title="Kick (article 2.2)",
        text="As in 2.2, and unlike art. 1.1 or article 9.9; at 12.30 h.",
    )
    new = _next(version)
    _vectors(version, **{"2_2": _axis(1)})
    _vectors(new, **{"2_4": _axis(1, 0.95, 2)})
    refs = {r["number"]: r for r in _pairs(admin, note)[1]["references"]}
    assert list(refs) == ["2.2", "1.1", "9.9"]
    assert refs["2.2"]["old"]["id"] == version.articles.get(number="2.2").pk
    assert refs["2.2"]["new"]["number"] == "2.4"
    assert round(refs["2.2"]["similarity"], 2) == 0.95
    assert refs["1.1"]["new"]["id"] == new.articles.get(number="1.1").pk
    assert refs["1.1"]["similarity"] is None
    # Not an article of the old edition: nothing to map it to.
    assert refs["9.9"]["old"] is None
    assert refs["9.9"]["new"] is None


# --- Claude proposes an update -------------------------------------------------


def _reply(claude, **fields):  # noqa: F811
    claude.script = [(json.dumps(fields, ensure_ascii=False), [])]


def _sent(claude) -> str:  # noqa: F811
    content = claude.calls[-1]["messages"][-1]["content"]
    return "\n".join(b["text"] for b in content if b["type"] == "text")


def _state(admin, note):
    return admin.get(f"{URL}{note.pk}/").json()["state"]


def _propose(admin, note, *articles):
    body = {"articles": [a.pk for a in articles]}
    return admin.post(f"{URL}{note.pk}/carry/draft/", body, format="json")


def test_claude_proposes_a_draft_on_the_new_edition(admin, claude, version) -> None:  # noqa: F811
    note = _note(version, "2.1", origin="Bulletin 3", text="Splashing: one exclusion.")
    new = _next(version)
    target = new.articles.get(number="2.1")
    _reply(claude, title="Splash 20 s", text="Splashing: 20 seconds out.")
    response = _propose(admin, note, target)
    assert response.status_code == 201, response.content
    out = response.json()
    assert (out["status"], out["author"]) == ("draft", "claude")
    draft = Interpretation.objects.get(pk=out["id"])
    assert draft.version == new
    assert list(draft.articles.all()) == [target]
    assert (draft.title, draft.text, draft.origin) == (
        "Splash 20 s",
        "Splashing: 20 seconds out.",
        "Bulletin 3",
    )
    note.refresh_from_db()
    assert note.carried_to == draft
    # Still to carry until the draft is validated.
    assert _state(admin, note) == "to_carry"
    assert admin.get(f"{URL}summary/").json() == {
        "to_carry": 1,
        "drafts": 1,
        "translations_stale": 0,
    }
    sent = _sent(claude)
    for part in (
        "Splashing: one exclusion.",
        "A player who splashes is excluded.",
        "A player who splashes is excluded for 20 seconds.",
        "Case 7",
    ):
        assert part in sent
    call = claude.calls[-1]
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert AIUsage.objects.get(kind="carry").outcome == "ok"
    # Validated: carried over.
    assert admin.post(f"{URL}{draft.pk}/validate/").status_code == 200
    assert _state(admin, note) == "carried"
    assert admin.get(f"{URL}summary/").json() == {
        "to_carry": 0,
        "drafts": 0,
        "translations_stale": 0,
    }


def test_a_new_proposal_replaces_the_last_one(admin, claude, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    target = _next(version).articles.get(number="2.1")
    _reply(claude, title="One", text="One.")
    first = _propose(admin, note, target).json()["id"]
    _reply(claude, title="Two", text="Two.")
    second = _propose(admin, note, target).json()["id"]
    assert not Interpretation.objects.filter(pk=first).exists()
    note.refresh_from_db()
    assert note.carried_to_id == second


def test_deleting_the_proposal_makes_it_to_carry_again(admin, claude, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    target = _next(version).articles.get(number="2.1")
    _reply(claude, title="One", text="One.")
    pk = _propose(admin, note, target).json()["id"]
    assert admin.delete(f"{URL}{pk}/").status_code == 204
    note.refresh_from_db()
    assert note.carried_to is None
    assert _state(admin, note) == "to_carry"


def test_carrying_by_hand_or_archiving_drops_the_proposal(
    admin,
    claude,  # noqa: F811
    version,  # noqa: F811
) -> None:
    note = _note(version, "2.1")
    target = _next(version).articles.get(number="2.1")
    _reply(claude, title="One", text="One.")
    pk = _propose(admin, note, target).json()["id"]
    body = {"articles": [target.pk], "title": "Mine", "text": "Mine."}
    copy = admin.post(f"{URL}{note.pk}/carry/", body, format="json")
    assert copy.status_code == 201, copy.content
    assert not Interpretation.objects.filter(pk=pk).exists()
    assert _state(admin, note) == "carried"
    other = _note(version, "2.2")
    pk = _propose(admin, other, target).json()["id"]
    assert admin.post(f"{URL}{other.pk}/archive/").status_code == 200
    assert not Interpretation.objects.filter(pk=pk).exists()
    assert _state(admin, other) == "archived"


def test_a_proposal_is_checked(admin, claude, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    _next(version)
    old = version.articles.get(number="2.1")
    _reply(claude, title="One", text="One.")
    response = _propose(admin, note, old)
    assert response.json()["code"] == "carry_wrong_version"
    assert _propose(admin, note).status_code == 400
    target = note.version.source.versions.get(active=True).articles.get(number="2.1")
    _reply(claude, title=" ", text="")
    assert _propose(admin, note, target).json()["code"] == "ai_bad_output"
    assert Interpretation.objects.count() == 1
    # Not to carry: refused before any call.
    calls = len(claude.calls)
    current = _note(target.version, "2.1")
    response = _propose(admin, current, target)
    assert response.status_code == 409
    assert len(claude.calls) == calls


def test_proposals_are_for_the_superadmin_only(claude, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    target = _next(version).articles.get(number="2.1")
    for client in (
        client_for(make_user("u@x.be")),
        client_for(make_admin(), mfa=False),
    ):
        assert _propose(client, note, target).status_code == 403
    assert not claude.calls
