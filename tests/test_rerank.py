"""Reranking the fused results, and searching in the reader's language (both off
by default: measured with run_eval before being turned on)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest

from apps.ai.models import AIUsage
from apps.api.errors import ServiceError
from apps.search import rerank as rerank_module
from apps.search import search as module
from apps.search.search import counterparts, search, searched_versions
from tests.test_search import FRENCH, fake, make  # noqa: F401 (fixture)


class FakeReranker:
    """Puts first the documents that contain `favourite`."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.favourite = ""
        self.down: ServiceError | None = None

    def __call__(self, query: str, documents: list[str], **_kw: Any) -> list[int]:
        self.calls.append((query, documents))
        if self.down:
            raise self.down
        order = range(len(documents))
        return sorted(order, key=lambda i: self.favourite not in documents[i])


@pytest.fixture
def reranker(monkeypatch):
    fake_reranker = FakeReranker()
    monkeypatch.setattr(module, "rerank", fake_reranker)
    return fake_reranker


def numbers(question: str, **kw: Any) -> list[str]:
    return [hit.number for hit in search(question, **kw)]


def test_off_by_default_no_call(reranker, settings) -> None:
    make()
    assert settings.SEARCH_RERANK is False
    numbers("who may delay the game?")
    assert reranker.calls == []


def test_the_reranker_orders_the_results(reranker, settings) -> None:
    make()
    plain = numbers("the game player")
    assert len(plain) > 2
    reranker.favourite = "delay"
    reranked = numbers("the game player", rerank=True)
    assert reranker.calls and reranker.calls[0][0] == "the game player"
    assert reranked[0] == "3.3"
    assert sorted(reranked) == sorted(plain)
    settings.SEARCH_RERANK = True
    assert numbers("the game player") == reranked


def test_it_reads_the_number_title_and_text(reranker) -> None:
    make()
    numbers("delay the game", rerank=True)
    documents = reranker.calls[0][1]
    assert any(d.startswith("3.3") and "delay" in d for d in documents)


def test_an_article_named_by_its_number_stays_first(reranker) -> None:
    make()
    reranker.favourite = "delay"
    assert numbers("article 2.1.1 delay", rerank=True)[0] == "2.1.1"


def test_a_reranker_failure_keeps_the_fused_order(reranker) -> None:
    make()
    reranker.down = ServiceError("ai_unavailable", "down", 502)
    assert numbers("the game player", rerank=True) == numbers("the game player")


def test_the_reader_language_is_searched_when_asked() -> None:
    make("be", "fr", FRENCH)
    make("be", "nl", FRENCH.replace("exclu ", "uitgesloten "))
    make("wa", "en")
    assert {v.language for v in searched_versions()} == {"fr", "en"}
    assert {v.language for v in searched_versions("nl")} == {"nl", "en"}
    # A language without an edition: the usual order.
    assert {v.language for v in searched_versions("es")} == {"fr", "en"}
    hits = search("uitgesloten", language="nl")
    assert {h.version.language for h in hits} <= {"nl", "en"} and hits
    both = counterparts(search("article 2.1", language="nl"), language="nl")
    assert {(h.version.source.slug, h.version.language) for h in both} == {
        ("be", "nl"),
        ("wa", "en"),
    }


class Response:
    def __init__(self, status: int, body: dict) -> None:
        self.status_code = status
        self.body = body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("POST", rerank_module.URL)
            raise httpx.HTTPStatusError(
                "x", request=request, response=httpx.Response(self.status_code)
            )

    def json(self) -> dict:
        return self.body


def test_the_voyage_call_is_counted(monkeypatch, settings, db) -> None:
    settings.VOYAGE_API_KEY = "k"
    sent = {}

    def post(url, **kw):
        sent.update(kw["json"], url=url)
        return Response(
            200,
            {
                "data": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.2},
                ],
                "usage": {"total_tokens": 1000},
            },
        )

    monkeypatch.setattr(rerank_module.httpx, "post", post)
    assert rerank_module.rerank("q", ["a", "b"]) == [1, 0]
    assert sent["url"] == rerank_module.URL
    assert sent["model"] == settings.VOYAGE_RERANK_MODEL
    assert sent["query"] == "q" and sent["documents"] == ["a", "b"]
    usage = AIUsage.objects.get()
    assert (usage.kind, usage.model, usage.input_tokens) == (
        "rerank",
        settings.VOYAGE_RERANK_MODEL,
        1000,
    )
    assert usage.cost == Decimal("0.00005")


@pytest.mark.parametrize(
    "answer",
    [
        Response(500, {}),
        Response(200, {"data": [{"index": 7}]}),
        Response(200, {"nope": 1}),
    ],
)
def test_a_bad_voyage_answer_is_unavailable(monkeypatch, settings, db, answer) -> None:
    settings.VOYAGE_API_KEY = "k"
    monkeypatch.setattr(rerank_module.httpx, "post", lambda url, **kw: answer)
    with pytest.raises(ServiceError) as exc:
        rerank_module.rerank("q", ["a", "b"])
    assert exc.value.code == "ai_unavailable"


def test_no_key_no_call(settings, db) -> None:
    settings.VOYAGE_API_KEY = ""
    with pytest.raises(ServiceError) as exc:
        rerank_module.rerank("q", ["a"])
    assert exc.value.code == "ai_not_configured"
