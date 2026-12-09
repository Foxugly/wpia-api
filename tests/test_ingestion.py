"""Importing rulebooks: idempotent, versioned, embeddings reused."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
from django.core.management import CommandError, call_command

from apps.ai.models import AIUsage
from apps.api.errors import ServiceError
from apps.rules.models import Interpretation, RuleArticle, RuleSource, RuleVersion
from apps.rules.services import activate, import_rules
from apps.search import embeddings
from apps.search.models import EMBEDDING_DIMENSIONS, Chunk

EXTRACT = Path(__file__).parent / "fixtures" / "extrait-fictif.md"
DATA = EXTRACT.read_bytes()

pytestmark = pytest.mark.django_db


class FakeEmbedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def __call__(self, texts: list[str], input_type: str, user: Any = None) -> Any:
        assert input_type == "document"
        self.texts += texts
        return [[float(len(t)), *[0.5] * (EMBEDDING_DIMENSIONS - 1)] for t in texts]


@pytest.fixture
def fake(monkeypatch):
    embedder = FakeEmbedder()
    monkeypatch.setattr("apps.rules.services.embed", embedder)
    return embedder


@pytest.fixture
def source():
    return RuleSource.objects.create(slug="wa", name="World Aquatics")


def run(source, edition="2030", data=DATA, **kw):
    return import_rules(
        source, edition=edition, language="en", data=data, name="x.md", **kw
    )


def test_import_writes_articles_and_searchable_chunks(source, fake) -> None:
    version = run(source).version
    assert (version.state, version.active) == ("ready", False)
    assert version.articles.count() == 13
    article = version.articles.get(number="2.1.1")
    assert article.text == "The goalkeeper wears a yellow cap."
    assert article.parent.number == "2.1"
    chunk = article.chunks.get()
    assert "2.1.1" in chunk.text and "PART ONE" in chunk.text
    assert chunk.embedding is not None and chunk.embedding_model
    assert Chunk.objects.filter(search="brutality").count() == 1
    with version.file.open("rb") as f:
        assert f.read() == DATA


def test_same_file_again_changes_nothing(source, fake) -> None:
    run(source)
    ids = set(RuleArticle.objects.values_list("pk", flat=True))
    calls = len(fake.texts)
    again = run(source)
    assert again.changed is False and len(fake.texts) == calls
    assert set(RuleArticle.objects.values_list("pk", flat=True)) == ids
    assert RuleVersion.objects.count() == 1


def test_new_edition_embeds_only_what_changed(source, fake) -> None:
    run(source)
    fake.texts.clear()
    result = run(source, "2031", DATA.replace(b"yellow cap", b"red cap"))
    assert (result.embedded, result.reused) == (1, 12)
    assert "red cap" in fake.texts[0]


def test_corrected_file_replaces_an_inactive_edition_only(source, fake) -> None:
    run(source)
    fake.texts.clear()
    changed = DATA.replace(b"yellow cap", b"red cap")
    version = run(source, data=changed).version
    assert RuleVersion.objects.count() == 1 and len(fake.texts) == 1
    assert version.articles.filter(text__contains="red cap").count() == 1
    activate(version)
    with pytest.raises(ServiceError) as exc:
        run(source)
    assert exc.value.code == "version_active"
    assert version.articles.filter(text__contains="red cap").count() == 1


def test_activation_replaces_the_active_version(source, fake) -> None:
    first, second = run(source).version, run(source, "2031").version
    activate(first)
    activate(second)
    first.refresh_from_db()
    assert (first.active, second.active) == (False, True)


def test_no_activation_until_every_embedding_exists(source, fake) -> None:
    version = run(source, with_embeddings=False).version
    assert not fake.texts
    with pytest.raises(ServiceError) as exc:
        activate(version)
    assert exc.value.code == "embeddings_missing"
    assert run(source).embedded == 13
    activate(version)


def test_failing_embeddings_keep_the_import(source, monkeypatch) -> None:
    down = ServiceError("ai_unavailable", "x", 502)
    monkeypatch.setattr("apps.rules.services.embed", mock.Mock(side_effect=down))
    with pytest.raises(ServiceError):
        run(source)
    assert RuleVersion.objects.get().articles.count() == 13


def test_unreadable_file_writes_nothing(source, fake) -> None:
    with pytest.raises(ServiceError) as exc:
        run(source, data=b"nothing numbered")
    assert exc.value.code == "invalid_file" and not RuleVersion.objects.exists()


def test_command_dry_run_then_import_and_activate(fake) -> None:
    out = io.StringIO()
    args = ["ingest_rules", str(EXTRACT), "--source=wa", "--edition=1", "--language=en"]
    call_command(*args, "--dry-run", stdout=out)
    assert "2.1.1" in out.getvalue() and "13 article(s)" in out.getvalue()
    assert not RuleSource.objects.exists()
    with pytest.raises(CommandError):
        call_command(*args, stdout=out)
    call_command(*args, "--source-name=WA", "--activate", stdout=out)
    assert RuleVersion.objects.get().active


def _voyage(monkeypatch, handler) -> None:
    transport = httpx.MockTransport(handler)

    def post(url, **kw):
        with httpx.Client(transport=transport) as client:
            return client.post(url, **kw)

    monkeypatch.setattr(embeddings.httpx, "post", post)


def test_voyage_batches_keep_order_and_log_the_cost(monkeypatch, settings) -> None:
    settings.VOYAGE_API_KEY = "k"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer k"
        assert body["input_type"] == "query" and len(body["input"]) <= embeddings.BATCH
        rows = [
            {"index": i, "embedding": [float(t)] * EMBEDDING_DIMENSIONS}
            for i, t in enumerate(body["input"])
        ]
        usage = {"total_tokens": 7}
        return httpx.Response(200, json={"data": rows[::-1], "usage": usage})

    _voyage(monkeypatch, handler)
    vectors = embeddings.embed([str(i) for i in range(100)], "query")
    assert [v[0] for v in vectors] == [float(i) for i in range(100)]
    assert [u.input_tokens for u in AIUsage.objects.all()] == [7, 7]


@pytest.mark.parametrize(
    ("status", "body"), [(500, "x"), (200, '{"data": []}'), (200, "<html>")]
)
def test_voyage_failures_are_coded(monkeypatch, settings, status, body) -> None:
    settings.VOYAGE_API_KEY = "k"
    _voyage(monkeypatch, lambda request: httpx.Response(status, text=body))
    with pytest.raises(ServiceError) as exc:
        embeddings.embed(["x"], "query")
    assert exc.value.code == "ai_unavailable"


def test_no_voyage_key_is_a_clear_error(settings) -> None:
    settings.VOYAGE_API_KEY = ""
    with pytest.raises(ServiceError) as exc:
        embeddings.embed(["x"], "query")
    assert exc.value.code == "ai_not_configured"


def test_a_chunk_carries_the_words_its_article_depends_on(source, fake) -> None:
    data = b"# 1 GOALS\n\n1.1 The posts must be:\n\n1.1.1 white; and\n"
    version = run(source, data=data).version
    chunk = version.articles.get(number="1.1.1").chunks.get()
    assert chunk.text == "1 GOALS\n1.1 The posts must be:\n1.1.1\nwhite; and"


def _rules(source, text: str) -> None:
    import_rules(source, edition="E", language="en", data=text.encode(), name="r.md")


def test_a_corrected_file_keeps_the_articles_and_their_interpretations(
    source, fake
) -> None:
    _rules(source, "# 1 FIELD\n\n1.1 It is wett.\n\n1.2 Old.\n\n1.2.1 Child.\n")
    article = RuleArticle.objects.get(number="1.1")
    note = Interpretation.objects.create(article=article, title="Case", text="Wet.")
    _rules(source, "# 1 FIELD\n\n1.1 It is wet.\n\n1.3 New.\n")
    article.refresh_from_db()
    assert article.text == "It is wet."
    assert list(article.interpretations.all()) == [note]
    numbers = RuleArticle.objects.order_by("position").values_list("number", flat=True)
    assert list(numbers) == ["1", "1.1", "1.3"]


def test_a_file_that_would_lose_an_interpretation_is_refused(source, fake) -> None:
    _rules(source, "# 1 FIELD\n\n1.1 Wet.\n\n1.2 Deep.\n")
    article = RuleArticle.objects.get(number="1.2")
    Interpretation.objects.create(article=article, title="Case", text="Deep.")
    with pytest.raises(ServiceError) as err:
        _rules(source, "# 1 FIELD\n\n1.1 Wet.\n")
    assert err.value.code == "interpretations_lost"
    assert Interpretation.objects.count() == 1


def test_a_nul_character_is_not_imported(source, fake) -> None:
    _rules(source, "# 1 FIELD\n\n1.1 W\x00et.\n")
    assert "\x00" not in RuleArticle.objects.get(number="1.1").text
