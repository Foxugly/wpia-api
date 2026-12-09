"""Every change of an interpretation is kept, append-only (invented texts)."""

from __future__ import annotations

import importlib
import json

import pytest
from django.apps import apps as django_apps

from apps.rules.models import Interpretation, InterpretationRevision
from apps.rules.services import activate, import_rules
from tests.factories import client_for, make_admin, make_note, make_user
from tests.test_answer import RULES, claude, version  # noqa: F401

pytestmark = pytest.mark.django_db
URL = "/api/v1/admin/interpretations/"


@pytest.fixture
def boss():
    return make_admin()


@pytest.fixture
def admin(boss):
    return client_for(boss)


def _history(admin, pk):
    response = admin.get(f"{URL}{pk}/history/")
    assert response.status_code == 200, response.content
    return response.json()


def _create(admin, version, **fields):  # noqa: F811
    body = {
        "articles": [version.articles.get(number="2.1").pk],
        "title": "Case 7",
        "text": "A player who juggles is excluded.",
        **fields,
    }
    response = admin.post(URL, body, format="json")
    assert response.status_code == 201, response.content
    return response.json()["id"]


def test_created_then_edited(admin, boss, version) -> None:  # noqa: F811
    pk = _create(admin, version)
    rule = version.articles.get(number="2.2")
    body = {"text": "A player who juggles twice is excluded.", "articles": [rule.pk]}
    assert admin.patch(f"{URL}{pk}/", body, format="json").status_code == 200
    rows = _history(admin, pk)
    # The latest first.
    assert [r["action"] for r in rows] == ["edit", "create"]
    edited, created = rows
    assert created["title"] == "Case 7"
    assert created["text"] == "A player who juggles is excluded."
    assert created["articles"] == [
        {"id": version.articles.get(number="2.1").pk, "number": "2.1"}
    ]
    assert created["status"] == "validated"
    assert created["version_label"] == str(version)
    assert created["user"] == boss.email
    assert created["at"]
    assert created["diff"] is None
    assert edited["articles"] == [{"id": rule.pk, "number": "2.2"}]
    # The text against the revision before it, word by word.
    assert edited["diff"] == [
        {"op": "equal", "text": "A player who juggles "},
        {"op": "insert", "text": "twice "},
        {"op": "equal", "text": "is excluded."},
    ]


def test_drafted_validated_carried_archived(admin, claude, version) -> None:  # noqa: F811
    note = make_note(version.articles.get(number="2.1"), title="t", text="x")
    other = make_note(version.articles.get(number="2.2"), title="u", text="y")
    new = import_rules(
        version.source,
        edition="2034",
        language="en",
        data=RULES.encode(),
        name="y.md",
    ).version
    activate(new)
    target = new.articles.get(number="2.1")
    # By hand.
    body = {"articles": [target.pk], "title": "t2", "text": "x2"}
    copy = admin.post(f"{URL}{note.pk}/carry/", body, format="json").json()["id"]
    assert [r["action"] for r in _history(admin, note.pk)] == ["carry"]
    assert [r["action"] for r in _history(admin, copy)] == ["create"]
    assert admin.post(f"{URL}{other.pk}/archive/").status_code == 200
    assert [r["action"] for r in _history(admin, other.pk)] == ["archive"]
    # By Claude, then validated.
    claude.script = [(json.dumps({"title": "d", "text": "z"}), [])]
    admin.delete(f"{URL}{copy}/")
    draft = admin.post(
        f"{URL}{note.pk}/carry/draft/", {"articles": [target.pk]}, format="json"
    ).json()["id"]
    assert [r["status"] for r in _history(admin, draft)] == ["draft"]
    assert admin.post(f"{URL}{draft}/validate/", {"text": "zz"}).status_code == 200
    rows = _history(admin, draft)
    assert [(r["action"], r["status"], r["text"]) for r in rows] == [
        ("validate", "validated", "zz"),
        ("create", "draft", "z"),
    ]
    assert [r["action"] for r in _history(admin, note.pk)] == ["carry", "carry"]


def test_append_only(version) -> None:  # noqa: F811
    note = make_note(version.articles.get(number="2.1"), title="t", text="x")
    from apps.rules.history import record

    revision = record(note, InterpretationRevision.EDIT, None)
    revision.title = "changed"
    with pytest.raises(ValueError):
        revision.save()


def test_the_existing_ones_get_a_first_revision(admin, version) -> None:  # noqa: F811
    note = make_note(version.articles.get(number="2.1"), title="t", text="x")
    migration = importlib.import_module(
        "apps.rules.migrations.0007_interpretation_revision"
    )
    migration.first_revisions(django_apps, None)
    (revision,) = note.revisions.all()
    assert (revision.action, revision.title, revision.text) == ("create", "t", "x")
    assert revision.articles == [
        {"id": version.articles.get(number="2.1").pk, "number": "2.1"}
    ]
    assert revision.user is None
    (row,) = _history(admin, note.pk)
    assert (row["action"], row["user"], row["diff"]) == ("create", None, None)


def test_deleted_with_its_interpretation(admin, version) -> None:  # noqa: F811
    pk = _create(admin, version)
    assert admin.delete(f"{URL}{pk}/").status_code == 204
    assert not InterpretationRevision.objects.exists()
    assert not Interpretation.objects.exists()


def test_history_is_for_the_superadmin_only(admin, version) -> None:  # noqa: F811
    pk = _create(admin, version)
    for client in (
        client_for(make_user("u@x.be")),
        client_for(make_admin("b@x.be"), mfa=False),
    ):
        assert client.get(f"{URL}{pk}/history/").status_code == 403
    assert admin.get(f"{URL}99999/history/").status_code == 404
