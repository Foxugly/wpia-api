# ruff: noqa: F401, F811 (imported fixtures)
"""Embedding jobs: visible, recoverable after a deploy, idempotent (no paid call)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from apps.api.errors import ServiceError
from apps.rules import services
from apps.rules.models import EmbeddingJob, RuleSource
from apps.rules.services import import_rules, not_embedded
from apps.search.models import EMBEDDING_DIMENSIONS
from tests.test_answer import RULES, claude, version
from tests.test_api import API, admin, upload

pytestmark = pytest.mark.django_db


class Embedder:
    """Counts the texts embedded; fails from call `fail_at` on (1-based)."""

    def __init__(self) -> None:
        self.calls: list[int] = []
        self.fail_at: int | None = None
        self.during: Any = None

    def __call__(self, texts: list[str], input_type: str, **_kw: Any) -> Any:
        self.calls.append(len(texts))
        if self.during:
            self.during()
        if self.fail_at and len(self.calls) >= self.fail_at:
            raise ServiceError("ai_unavailable", "x", 502)
        return [[1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1) for _ in texts]


@pytest.fixture
def embedder(monkeypatch):
    fake = Embedder()
    monkeypatch.setattr("apps.rules.services.embed", fake)
    # Two passages per step: progress is saved between them.
    monkeypatch.setattr(services, "PROGRESS_BATCH", 2)
    return fake


@pytest.fixture
def source():
    return RuleSource.objects.create(slug="frbn", name="FRBN")


def imported(source, embedder, **kw: Any):
    return import_rules(
        source,
        edition="E",
        language="en",
        data=RULES.encode(),
        name="r.md",
        with_embeddings=False,
        **kw,
    ).version


def job_of(version) -> EmbeddingJob:
    return EmbeddingJob.objects.get(version=version)


def test_an_import_shows_its_finished_job(admin, embedder, source) -> None:
    body = upload(admin, source).json()
    job = body["embedding"]
    assert (job["state"], job["done"], job["total"], job["error"]) == ("done", 7, 7, "")
    assert job["updated_at"]
    assert body["missing_embeddings"] == 0
    # Steps of two passages: progress was saved four times.
    assert embedder.calls == [2, 2, 2, 1]


def test_a_failed_job_keeps_its_progress_and_resumes_where_it_stopped(
    admin, embedder, source
) -> None:
    embedder.fail_at = 3
    version = imported(source, embedder)
    with pytest.raises(ServiceError):
        services.embed_version(version)
    job = job_of(version)
    assert (job.state, job.done, job.total, job.error) == (
        "failed",
        4,
        7,
        "ai_unavailable",
    )
    assert not_embedded(version).count() == 3
    embedder.fail_at = None
    embedder.calls.clear()
    response = admin.post(f"{API}admin/versions/{version.pk}/embed/")
    assert response.status_code == 202
    got = response.json()["embedding"]
    assert (got["state"], got["done"], got["total"], got["error"]) == ("done", 3, 3, "")
    # Only the missing passages were paid for.
    assert sum(embedder.calls) == 3


def test_a_job_silent_for_20_minutes_is_shown_failed_and_can_be_relaunched(
    admin, embedder, source
) -> None:
    version = imported(source, embedder)
    EmbeddingJob.objects.create(
        version=version,
        state=EmbeddingJob.RUNNING,
        done=2,
        total=7,
        heartbeat=timezone.now() - timedelta(minutes=21),
    )
    row = admin.get(f"{API}admin/versions/").json()[0]
    assert row["embedding"]["state"] == "failed"
    assert row["embedding"]["error"] == "embedding_interrupted"
    response = admin.post(f"{API}admin/versions/{version.pk}/embed/")
    assert response.json()["embedding"]["state"] == "done"


def test_a_running_job_is_not_started_twice(admin, embedder, source) -> None:
    version = imported(source, embedder)
    EmbeddingJob.objects.create(
        version=version,
        state=EmbeddingJob.RUNNING,
        heartbeat=timezone.now() - timedelta(minutes=19),
    )
    response = admin.post(f"{API}admin/versions/{version.pk}/embed/")
    assert (response.status_code, response.json()["code"]) == (409, "embedding_running")
    assert not embedder.calls
    row = admin.get(f"{API}admin/versions/").json()[0]
    assert row["embedding"]["state"] == "running"


def test_a_job_replaced_by_a_relaunch_stops(embedder, source) -> None:
    version = imported(source, embedder)

    def relaunched() -> None:
        # Meanwhile, marked stale and started again: this run is no longer the one.
        EmbeddingJob.objects.filter(version=version).update(run=99, done=0)

    embedder.during = relaunched
    services.embed_version(version)
    assert embedder.calls == [2]  # stopped after its step
    job = job_of(version)
    assert (job.run, job.state, job.done) == (99, "running", 0)


def test_a_version_without_job_has_no_embedding_state(admin, embedder, source) -> None:
    imported(source, embedder)
    assert admin.get(f"{API}admin/versions/").json()[0]["embedding"] is None


def test_a_reimport_during_a_job_leaves_it_running(admin, embedder, source) -> None:
    version = imported(source, embedder)
    EmbeddingJob.objects.create(
        version=version, state=EmbeddingJob.RUNNING, heartbeat=timezone.now()
    )
    response = upload(admin, source, RULES.replace("kicks", "bites"), edition="E")
    assert response.status_code == 201, response.content
    assert response.json()["embedding"]["state"] == "running"


def test_the_thread_records_an_unexpected_crash(
    embedder, source, settings, monkeypatch
) -> None:
    settings.WPIA_JOBS_ASYNC = True
    threads: list[Any] = []

    class Inline:
        def __init__(self, target: Any, **_kw: Any) -> None:
            self.target = target

        def start(self) -> None:
            threads.append(self)
            self.target()

    monkeypatch.setattr(services.threading, "Thread", Inline)
    monkeypatch.setattr(services.connections, "close_all", lambda: None)
    version = imported(source, embedder)
    embedder.during = lambda: 1 / 0
    services.start_embedding(version)
    assert len(threads) == 1
    job = job_of(version)
    assert (job.state, job.error) == ("failed", "embedding_failed")
