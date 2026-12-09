# ruff: noqa: F401, F811 (imported fixtures)
"""Interpretations across languages: Claude proposes the translations, the
superadmin validates them, an edited source marks them « to review » (fake
Claude, invented texts)."""

from __future__ import annotations

import json

import pytest

from apps.ai.models import AIUsage
from apps.rules.models import Interpretation, InterpretationRevision, RuleSource
from apps.rules.services import activate, import_rules, save_interpretation
from tests.factories import client_for, make_admin
from tests.test_answer import RULES, claude, version

pytestmark = pytest.mark.django_db
URL = "/api/v1/admin/interpretations/"
#: The same invented rulebook in French and in Dutch (2.2 missing in Dutch).
FR = RULES.replace(
    "A player who splashes is excluded.", "Un joueur qui éclabousse sort."
)
NL = RULES.replace(
    "A player who splashes is excluded.", "Een speler die spat wordt uitgesloten."
).replace("2.2 A player who kicks is sent off.\n", "")


@pytest.fixture
def admin():
    return client_for(make_admin())


@pytest.fixture
def frbn():
    """FRBN 2031 in French, Dutch and English; an older Dutch edition, inactive."""
    source = RuleSource.objects.create(slug="frbn", name="FRBN", priority=1)
    out = {}
    for language, text in (("fr", FR), ("nl", NL), ("en", RULES)):
        out[language] = import_rules(
            source, edition="2031", language=language, data=text.encode(), name="f.md"
        ).version
        activate(out[language])
    import_rules(source, edition="2029", language="nl", data=NL.encode(), name="o.md")
    return out


def _note(version, *numbers, **fields):
    articles = [version.articles.get(number=n) for n in numbers]
    fields.setdefault("title", "Cas 7")
    fields.setdefault("text", "Éclabousser : exclusion.")
    return save_interpretation(Interpretation(**fields), articles)


def _replies(claude, *pairs):
    """Each call answers the next (title, text)."""
    replies = iter(pairs)

    def stream(**kw):
        title, text = next(replies)
        claude.script = [(json.dumps({"title": title, "text": text}), [])]
        claude.calls.append(kw)
        return claude

    claude.beta.messages.stream = stream


def _translate(admin, note, **body):
    return admin.post(f"{URL}{note.pk}/translate/", body, format="json")


def _sent(call) -> str:
    content = call["messages"][-1]["content"]
    return "\n".join(b["text"] for b in content if b["type"] == "text")


def test_claude_proposes_a_draft_in_each_other_language(admin, claude, frbn) -> None:
    note = _note(frbn["fr"], "2.1", "2.2", origin="Bulletin 3")
    other = RuleSource.objects.create(slug="wa", name="World Aquatics")
    activate(
        import_rules(
            other, edition="2031", language="en", data=RULES.encode(), name="w.md"
        ).version
    )
    _replies(claude, ("Case 7", "Splash: out."), ("Geval 7", "Spatten: uitsluiting."))
    response = _translate(admin, note)
    assert response.status_code == 201, response.content
    out = response.json()
    # Same source and edition only: never World Aquatics, never an inactive one.
    assert [r["language"] for r in out] == ["en", "nl"]
    by = {r["language"]: r for r in out}
    assert by["nl"]["missing"] == ["2.2"]
    assert by["en"]["missing"] == []
    nl = Interpretation.objects.get(pk=by["nl"]["interpretation"]["id"])
    assert (nl.status, nl.author, nl.version) == ("draft", "claude", frbn["nl"])
    assert (nl.title, nl.text, nl.origin) == (
        "Geval 7",
        "Spatten: uitsluiting.",
        "Bulletin 3",
    )
    assert [a.number for a in nl.articles.all()] == ["2.1"]
    assert nl.translated_from == note
    note.refresh_from_db()
    assert note.group is not None and nl.group == note.group
    assert Interpretation.objects.filter(group=note.group).count() == 3
    # Claude reads the target version's own words for the same numbers.
    sent = _sent(claude.calls[-1])
    assert "Een speler die spat wordt uitgesloten." in sent
    assert "Un joueur qui éclabousse sort." in sent
    assert "Éclabousser : exclusion." in sent
    assert AIUsage.objects.filter(kind="translate").count() == 2
    assert nl.revisions.get().action == InterpretationRevision.TRANSLATE
    # The group, on each card.
    card = admin.get(f"{URL}{note.pk}/").json()
    assert [(t["language"], t["status"]) for t in card["translations"]] == [
        ("en", "draft"),
        ("fr", "validated"),
        ("nl", "draft"),
    ]


def test_only_a_validated_one_is_translated(admin, claude, frbn) -> None:
    note = _note(frbn["fr"], "2.1", status="draft", author="claude")
    response = _translate(admin, note)
    assert response.json()["code"] == "interpretation_not_validated"
    assert claude.calls == []


def test_a_language_already_done_is_skipped_a_draft_replaced(
    admin, claude, frbn
) -> None:
    note = _note(frbn["fr"], "2.1")
    _replies(claude, ("A", "a."), ("B", "b."), ("C", "c."))
    first = {r["language"]: r for r in _translate(admin, note).json()}
    en = first["en"]["interpretation"]["id"]
    assert admin.post(f"{URL}{en}/validate/").status_code == 200
    again = _translate(admin, note).json()
    # English validated and up to date: no call; the Dutch draft replaced.
    assert [r["language"] for r in again] == ["nl"]
    assert not Interpretation.objects.filter(
        pk=first["nl"]["interpretation"]["id"]
    ).exists()
    assert len(claude.calls) == 3


def test_no_article_of_that_number_no_draft(admin, claude, frbn) -> None:
    note = _note(frbn["fr"], "2.2")
    _replies(claude, ("Case", "x."))
    out = {r["language"]: r for r in _translate(admin, note).json()}
    assert out["nl"]["interpretation"] is None
    assert out["nl"]["missing"] == ["2.2"]
    assert out["en"]["interpretation"] is not None
    assert len(claude.calls) == 1


def test_an_edited_source_marks_its_translations_to_review(admin, claude, frbn) -> None:
    note = _note(frbn["fr"], "2.1")
    _replies(claude, ("A", "a."), ("B", "b."), ("A2", "a2."))
    out = {
        r["language"]: r["interpretation"]["id"] for r in _translate(admin, note).json()
    }
    admin.post(f"{URL}{out['en']}/validate/")
    # Only an edit of the meaning counts.
    admin.patch(f"{URL}{note.pk}/", {"origin": "Bulletin 4"}, format="json")
    assert not Interpretation.objects.get(pk=out["en"]).translation_stale
    admin.patch(f"{URL}{note.pk}/", {"text": "Autre chose."}, format="json")
    en = Interpretation.objects.get(pk=out["en"])
    # A draft is not reviewed: it is not validated yet.
    assert en.translation_stale
    assert not Interpretation.objects.get(pk=out["nl"]).translation_stale
    assert admin.get(f"{URL}summary/").json()["translations_stale"] == 1
    listed = admin.get(f"{URL}?translation=stale").json()["results"]
    assert [n["id"] for n in listed] == [en.pk]
    assert listed[0]["translation_stale"] is True
    # Re-proposed: validating the new draft updates the one to review.
    again = _translate(admin, note, versions=[frbn["en"].pk]).json()
    assert [r["language"] for r in again] == ["en"]
    draft = again[0]["interpretation"]["id"]
    done = admin.post(f"{URL}{draft}/validate/")
    assert done.status_code == 200, done.content
    assert done.json()["id"] == en.pk
    en.refresh_from_db()
    assert (en.title, en.text, en.translation_stale) == ("A2", "a2.", False)
    assert not Interpretation.objects.filter(pk=draft).exists()
    assert en.revisions.first().action == InterpretationRevision.TRANSLATE
    assert admin.get(f"{URL}summary/").json()["translations_stale"] == 0


def test_editing_the_translation_itself_clears_the_flag(admin, claude, frbn) -> None:
    note = _note(frbn["fr"], "2.1")
    _replies(claude, ("A", "a."), ("B", "b."))
    out = {
        r["language"]: r["interpretation"]["id"] for r in _translate(admin, note).json()
    }
    admin.post(f"{URL}{out['en']}/validate/")
    admin.patch(f"{URL}{note.pk}/", {"title": "Autre"}, format="json")
    assert Interpretation.objects.get(pk=out["en"]).translation_stale
    admin.patch(f"{URL}{out['en']}/", {"text": "Fixed."}, format="json")
    assert not Interpretation.objects.get(pk=out["en"]).translation_stale
    # And it does not mark its source.
    assert not Interpretation.objects.get(pk=note.pk).translation_stale


def test_superadmin_only(frbn) -> None:
    from tests.factories import make_user

    note = _note(frbn["fr"], "2.1")
    user = client_for(make_user("p@x.be"))
    assert _translate(user, note).status_code == 403
