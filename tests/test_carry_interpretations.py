"""An interpretation of a replaced edition is carried over by hand (invented texts)."""

from __future__ import annotations

import pytest

from apps.chat import answer
from apps.rules.models import Interpretation
from apps.rules.services import activate, import_rules, save_interpretation
from tests.factories import client_for, make_admin, make_user
from tests.test_answer import RULES, claude, version  # noqa: F401

pytestmark = pytest.mark.django_db
URL = "/api/v1/admin/interpretations/"
#: The next edition: 2.1 reworded, 2.2 gone.
NEXT = RULES.replace("is excluded", "is excluded for 20 seconds").replace(
    "2.2 A player who kicks is sent off.\n", ""
)


@pytest.fixture
def admin():
    return client_for(make_admin())


def _note(version, *numbers, **fields):  # noqa: F811
    articles = [version.articles.get(number=n) for n in numbers]
    fields.setdefault("title", "Case 7")
    fields.setdefault("text", "Juggling.")
    return save_interpretation(Interpretation(**fields), articles)


def _next(version, text=NEXT):  # noqa: F811
    out = import_rules(
        version.source, edition="2034", language="en", data=text.encode(), name="y.md"
    ).version
    activate(out)
    return out


def _states(admin, **params):
    rows = admin.get(URL, params).json()["results"]
    return {row["id"]: row["state"] for row in rows}


def test_detected_once_a_new_edition_is_active(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    assert _states(admin) == {note.pk: "current"}
    assert admin.get(f"{URL}summary/").json()["to_carry"] == 0
    _next(version)
    assert _states(admin) == {note.pk: "to_carry"}
    assert _states(admin, state="to_carry") == {note.pk: "to_carry"}
    assert admin.get(f"{URL}summary/").json()["to_carry"] == 1


def test_a_version_merely_deactivated_is_not_replaced(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    version.active = False
    version.save()
    assert _states(admin) == {note.pk: "current"}
    # Another language is another rulebook.
    import_rules(
        version.source, edition="2034", language="fr", data=NEXT.encode(), name="f.md"
    )
    assert admin.get(URL, {"state": "to_carry"}).json()["count"] == 0


def test_the_proposal_pairs_articles_by_number(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.1", "2.2")
    new = _next(version)
    out = admin.get(f"{URL}{note.pk}/carry/").json()
    assert out["target"] == {"id": new.pk, "label": str(new)}
    first, second = out["articles"]
    assert first["number"] == "2.1"
    assert first["old"]["text"] == "A player who splashes is excluded."
    assert first["new"]["id"] == new.articles.get(number="2.1").pk
    assert first["new"]["text"].endswith("for 20 seconds.")
    assert first["changed"] is True
    # Missing from the new edition: flagged.
    assert second["number"] == "2.2"
    assert second["new"] is None
    assert second["changed"] is True


def test_an_unchanged_article_is_said_so(admin, version) -> None:  # noqa: F811
    note = _note(version, "1.1")
    _next(version)
    row = admin.get(f"{URL}{note.pk}/carry/").json()["articles"][0]
    assert row["changed"] is False


def test_carried_over_as_a_copy_linked_from_the_old(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.1", "2.2", origin="Bulletin 3")
    new = _next(version)
    target = new.articles.get(number="2.1")
    before = answer.reuse_key("splashes")
    body = {"articles": [target.pk], "title": "Case 7b", "text": "Juggling more."}
    response = admin.post(f"{URL}{note.pk}/carry/", body, format="json")
    assert response.status_code == 201, response.content
    copy = Interpretation.objects.get(pk=response.json()["id"])
    assert copy.version == new
    assert list(copy.articles.all()) == [target]
    assert (copy.title, copy.text, copy.origin) == ("Case 7b", "Juggling more.", "")
    note.refresh_from_db()
    # The old one stays on its edition, as history.
    assert note.version == version
    assert note.carried_to == copy
    assert _states(admin) == {note.pk: "carried", copy.pk: "current"}
    assert admin.get(URL, {"state": "to_carry"}).json()["count"] == 0
    assert admin.get(f"{URL}{note.pk}/").json()["carried_to"] == copy.pk
    # The answers now read it.
    assert answer.reuse_key("splashes") != before
    # Only once.
    again = admin.post(f"{URL}{note.pk}/carry/", body, format="json")
    assert again.status_code == 409
    assert again.json()["code"] == "interpretation_not_to_carry"


def test_carried_only_to_the_edition_in_force(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    _next(version)
    old = version.articles.get(number="2.1")
    body = {"articles": [old.pk], "title": "t", "text": "t"}
    response = admin.post(f"{URL}{note.pk}/carry/", body, format="json")
    assert response.status_code == 400
    assert response.json()["code"] == "carry_wrong_version"
    assert Interpretation.objects.count() == 1


def test_a_current_one_is_not_carried(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    target = version.articles.get(number="2.1")
    body = {"articles": [target.pk], "title": "t", "text": "t"}
    response = admin.post(f"{URL}{note.pk}/carry/", body, format="json")
    assert response.status_code == 409
    assert admin.get(f"{URL}{note.pk}/carry/").status_code == 409


def test_archived_without_a_copy(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.2")
    _next(version)
    response = admin.post(f"{URL}{note.pk}/archive/")
    assert response.status_code == 200, response.content
    assert response.json()["state"] == "archived"
    assert Interpretation.objects.count() == 1
    assert admin.get(URL, {"state": "to_carry"}).json()["count"] == 0
    assert admin.post(f"{URL}{note.pk}/archive/").status_code == 409


def test_deleting_the_copy_makes_it_to_carry_again(admin, version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    new = _next(version)
    body = {"articles": [new.articles.get(number="2.1").pk], "title": "t", "text": "t"}
    pk = admin.post(f"{URL}{note.pk}/carry/", body, format="json").json()["id"]
    admin.delete(f"{URL}{pk}/")
    assert _states(admin) == {note.pk: "to_carry"}


def test_an_unknown_state_filter_is_refused(admin, version) -> None:  # noqa: F811
    response = admin.get(URL, {"state": "nope"})
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_filter"


def test_superadmin_only(version) -> None:  # noqa: F811
    note = _note(version, "2.1")
    _next(version)
    user = client_for(make_user("u@x.be"))
    no_mfa = client_for(make_admin(), mfa=False)
    for client in (user, no_mfa):
        assert client.get(f"{URL}summary/").status_code == 403
        assert client.get(f"{URL}{note.pk}/carry/").status_code == 403
        assert client.post(f"{URL}{note.pk}/carry/", {}).status_code == 403
        assert client.post(f"{URL}{note.pk}/archive/").status_code == 403
    note.refresh_from_db()
    assert note.archived_at is None
