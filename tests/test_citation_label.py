"""The label a citation shows: the source's name once (invented rules only)."""

from __future__ import annotations

from importlib import import_module

import pytest
from django.apps import apps

from apps.chat.models import Conversation, Message, MessageCitation
from apps.chat.passages import Block
from apps.rules.models import RuleArticle, RuleSource, RuleVersion
from tests.factories import make_note, make_user


def article(source: str, edition: str, number: str) -> RuleArticle:
    src, _ = RuleSource.objects.get_or_create(name=source, slug=source.lower()[:20])
    version = RuleVersion.objects.create(source=src, edition=edition, language="fr")
    return RuleArticle.objects.create(
        version=version, number=number, position=1, text="Invented text."
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("source", "edition", "number", "label"),
    [
        ("World Aquatics", "2030", "2.1", "World Aquatics 2030, article 2.1"),
        ("World Aquatics", "2030", "WP 21.3", "World Aquatics 2030, WP 21.3"),
        ("World Aquatics", "2030", "Annex 3", "World Aquatics 2030, Annex 3"),
        # The number repeats the source's name: said once.
        ("XYZB", "2031-2032", "XYZB 1", "XYZB 1 (2031-2032)"),
        ("Blue League", "2031", "Blue League B3", "Blue League B3 (2031)"),
        # Only the whole name: no half match.
        ("Blue League", "2031", "Blue 4", "Blue League 2031, Blue 4"),
        ("XYZB", "2031", "XYZBC 1", "XYZB 2031, XYZBC 1"),
    ],
)
def test_the_label(source, edition, number, label) -> None:
    assert Block(article(source, edition, number)).label == label


@pytest.mark.django_db
def test_an_interpretation_follows_the_number() -> None:
    rule = article("XYZB", "2031-2032", "XYZB 1")
    note = make_note(rule, title="Made-up case")
    assert Block(rule, note).label == "XYZB 1 (2031-2032) (Made-up case)"


@pytest.mark.django_db
def test_the_stored_labels_are_rewritten() -> None:
    RuleSource.objects.create(name="XYZB", slug="xyzb")
    RuleSource.objects.create(name="Blue League", slug="blue")
    conversation = Conversation.objects.create(user=make_user("u@x.be"))
    message = Message.objects.create(conversation=conversation, role="assistant")
    labels = {
        "XYZB 2031-2032, XYZB 1": "XYZB 1 (2031-2032)",
        "XYZB 2031-2032, XYZB 1 (Made-up case)": "XYZB 1 (2031-2032) (Made-up case)",
        "Blue League 2031, Blue League B3": "Blue League B3 (2031)",
        # Already right, or not of that form: kept.
        "XYZB 1 (2031-2032)": "XYZB 1 (2031-2032)",
        "World Aquatics 2030, article 2.1": "World Aquatics 2030, article 2.1",
        "Blue League 2031, Blue 4": "Blue League 2031, Blue 4",
        "Gone 2020, Gone 1": "Gone 2020, Gone 1",  # an unknown source
    }
    for position, old in enumerate(labels, 1):
        MessageCitation.objects.create(message=message, position=position, label=old)
    import_module("apps.chat.migrations.0006_citation_label").relabel(apps, None)
    assert [c.label for c in message.citations.all()] == list(labels.values())
