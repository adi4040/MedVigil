import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi.testclient import TestClient
from google.genai import errors, types
import httpx
import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.document import EMBEDDING_DIMENSIONS, DocumentChunk, DocumentContent, UploadedDocument
from app.services.embeddings import provider
from app.services.embeddings.jobs import reset_embedding_job, utcnow
from app.services.embeddings.pipeline import embed_document
from app.services.embeddings.store import EmbeddingJobStore
from sqlalchemy.orm import sessionmaker


JOBS_URL = "/api/v1/documents/embedding-jobs"


@pytest.fixture
def embedding_db(tmp_path):
    # Use a disposable database migrated to head to exercise the actual pgvector type.
    postgres = os.getenv("EMBEDDING_TEST_DATABASE_URL")
    if postgres:
        sync_url = postgres.replace("postgresql://", "postgresql+psycopg://", 1)
        async_url = postgres.replace("postgresql://", "postgresql+asyncpg://", 1)
    else:
        path = (tmp_path / "embeddings.db").as_posix()
        sync_url = f"sqlite:///{path}"
        async_url = f"sqlite+aiosqlite:///{path}"

    engine = create_engine(sync_url)
    async_engine = create_async_engine(async_url, poolclass=NullPool)
    if not postgres:
        Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    async_sessions = async_sessionmaker(async_engine, expire_on_commit=False)

    async def override_db():
        async with async_sessions() as session:
            yield session

    content_ids = []

    def seed(*, queued=False, chunk_count=3):
        content_id = str(uuid4())
        content = DocumentContent(
            id=content_id, size_bytes=12, sha256=f"{uuid4().hex}{uuid4().hex}",
            storage_bucket="test", object_key=f"{content_id}.pdf", ingestion_status="ready", chunk_count=chunk_count,
        )
        doc = UploadedDocument(original_filename="sample.pdf", content=content)
        job_id = reset_embedding_job(content, "queued") if queued else None
        with sessions.begin() as session:
            session.add(doc)
            session.add_all([
                DocumentChunk(
                    document_content=content, chunk_index=index, content=f"Chunk {index}",
                    metadata_json={"document_title": "Example title"} if index == 0 else None,
                )
                for index in range(chunk_count)
            ])
        content_ids.append(content_id)
        return doc.id, content_id, job_id

    app.dependency_overrides[get_db] = override_db
    try:
        yield sessions, seed
    finally:
        app.dependency_overrides.pop(get_db, None)
        if postgres:
            with sessions.begin() as session:
                session.execute(delete(UploadedDocument).where(UploadedDocument.content_id.in_(content_ids)))
                session.execute(delete(DocumentContent).where(DocumentContent.id.in_(content_ids)))
        engine.dispose()
        asyncio.run(async_engine.dispose())


def test_interrupted_job_is_visible_can_continue_and_can_cancel(embedding_db, monkeypatch):
    sessions, seed = embedding_db
    doc_id, content_id, job_id = seed(queued=True)
    pending_id, _, _ = seed()
    url = f"/api/v1/documents/{doc_id}"
    publish = Mock(return_value=True)
    monkeypatch.setattr("app.api.v1.document_embeddings.publish_embedding_job", publish)

    interrupted = EmbeddingJobStore(sessions, content_id, job_id)
    assert interrupted.claim()
    first, second, third = interrupted.load_batch(-1, 3)
    assert interrupted.save_batch([(first.id, [0.125] * EMBEDDING_DIMENSIONS)], None)
    with sessions.begin() as session:
        session.get(DocumentContent, content_id).embedding_lease_until = utcnow() - timedelta(seconds=1)
        alias = UploadedDocument(content_id=content_id, original_filename="alias.pdf", created_at=utcnow() + timedelta(seconds=1))
        session.add(alias)

    with TestClient(app) as api:
        jobs = {job["document_id"]: job["embedding"] for job in api.get(JOBS_URL).json()["items"]}
        assert jobs[pending_id]["status"] == "pending"
        assert jobs[doc_id]["status"] == "interrupted"
        assert jobs[doc_id]["embedded_chunks"] == 1
        assert jobs[doc_id]["can_continue"] and jobs[doc_id]["can_cancel"]
        assert alias.id not in jobs

        response = api.post(f"{url}/embeddings/continue")
        assert response.json()["embedding"]["status"] == "queued"
        new_job_id = publish.call_args.args[1]
        assert publish.call_args.args[0] == content_id
        assert new_job_id != job_id
        assert not interrupted.save_batch([(second.id, [0.25] * EMBEDDING_DIMENSIONS)], None)

        running = EmbeddingJobStore(sessions, content_id, new_job_id)
        assert running.claim()
        assert not EmbeddingJobStore(sessions, content_id, new_job_id).claim()
        assert [chunk.id for chunk in running.load_batch(-1, 3)] == [second.id, third.id]
        assert api.post(f"{url}/embeddings/continue").json()["embedding"]["status"] == "processing"
        publish.assert_called_once()

        cancelled = api.post(f"/api/v1/documents/{alias.id}/embeddings/cancel").json()["embedding"]
        assert cancelled["status"] == "cancelled"
        assert cancelled["can_continue"] and not cancelled["can_cancel"]
        assert not running.save_batch([(second.id, [0.25] * EMBEDDING_DIMENSIONS)], None)

    with TestClient(app) as restarted:
        status = restarted.get(f"{url}?include_chunks=true").json()
        assert status["ingestion_status"] == "ready"
        assert status["embedding"]["status"] == "cancelled"
        assert status["embedding"]["embedded_chunks"] == 1
        assert "embedding" not in status["chunks"][0]
        resumed = restarted.post(f"{url}/embeddings/continue")
        assert resumed.json()["embedding"]["embedded_chunks"] == 1
        assert resumed.json()["embedding"]["status"] == "queued"


def test_worker_writes_successes_to_their_rows_and_retries_only_missing_chunks(embedding_db, monkeypatch):
    sessions, seed = embedding_db
    _, content_id, job_id = seed(queued=True)
    monkeypatch.setattr(settings, "EMBEDDING_BATCH_SIZE", 2)
    monkeypatch.setattr(settings, "EMBEDDING_CONCURRENCY", 2)
    monkeypatch.setattr(provider._pacer, "wait", AsyncMock())
    calls = []
    inflight = peak = 0
    resume = False

    @asynccontextmanager
    async def fake_provider():
        allow_first = asyncio.Event()

        async def request(*, model, contents, config):
            nonlocal inflight, peak
            assert model == "gemini-embedding-2"
            assert config.output_dimensionality == EMBEDDING_DIMENSIONS
            calls.append(contents)
            index = int(contents[-1])
            inflight += 1
            peak = max(peak, inflight)
            try:
                if index == 1 and not resume:
                    allow_first.set()
                    return types.EmbedContentResponse(embeddings=[types.ContentEmbedding(values=[0.25])])
                if index == 0:
                    await allow_first.wait()
                return types.EmbedContentResponse(
                    embeddings=[types.ContentEmbedding(values=[(index + 1) / 8] * EMBEDDING_DIMENSIONS)]
                )
            finally:
                inflight -= 1

        yield provider.GeminiEmbedder(SimpleNamespace(models=SimpleNamespace(embed_content=request)))

    def vectors():
        with sessions() as session:
            return dict(session.execute(
                select(DocumentChunk.chunk_index, DocumentChunk.embedding).where(DocumentChunk.content_id == content_id)
            ).all())

    assert asyncio.run(embed_document(EmbeddingJobStore(sessions, content_id, job_id), fake_provider)) == "failed"
    assert peak == 2
    assert sorted(calls) == [
        "title: Example title | text: Chunk 0", "title: none | text: Chunk 1", "title: none | text: Chunk 2",
    ]
    saved = vectors()
    assert list(saved[0]) == [0.125] * EMBEDDING_DIMENSIONS
    assert saved[1] is None
    assert list(saved[2]) == [0.375] * EMBEDDING_DIMENSIONS

    calls.clear()
    resume = True
    with sessions.begin() as session:
        doc = session.get(DocumentContent, content_id)
        assert doc.embedding_error_code == "invalid_vector"
        next_job = reset_embedding_job(doc, "queued")

    assert asyncio.run(embed_document(EmbeddingJobStore(sessions, content_id, next_job), fake_provider)) == "ready"
    assert calls == ["title: none | text: Chunk 1"]
    assert list(vectors()[1]) == [0.25] * EMBEDDING_DIMENSIONS


@pytest.mark.asyncio
async def test_gemini_rate_limit_retries_the_same_chunk_after_retry_after(monkeypatch):
    monkeypatch.setattr(provider._pacer, "wait", AsyncMock())
    sleep = AsyncMock()
    monkeypatch.setattr(provider.asyncio, "sleep", sleep)
    request = AsyncMock(side_effect=[
        errors.APIError(429, {}, httpx.Response(429, headers={"Retry-After": "3"})),
        types.EmbedContentResponse(embeddings=[types.ContentEmbedding(values=[0.125] * EMBEDDING_DIMENSIONS)]),
    ])
    retrying = Mock()
    embedder = provider.GeminiEmbedder(SimpleNamespace(models=SimpleNamespace(embed_content=request)))

    assert len(await embedder.embed("Title", "Text", retrying)) == EMBEDDING_DIMENSIONS
    retrying.assert_called_once_with("rate_limited")
    sleep.assert_awaited_once_with(3)
    assert [call.kwargs["contents"] for call in request.await_args_list] == ["title: Title | text: Text"] * 2


def test_dispatch_failure_keeps_parsing_ready_and_empty_document_is_skipped(embedding_db, monkeypatch):
    _, seed = embedding_db
    doc_id, _, _ = seed()
    empty_id, _, _ = seed(chunk_count=0)
    monkeypatch.setattr("app.api.v1.document_embeddings.publish_embedding_job", lambda *_: False)
    url = f"/api/v1/documents/{doc_id}"

    with TestClient(app) as api:
        assert api.post(f"{url}/embeddings/continue").json()["embedding"]["error_code"] == "queue_unavailable"
        status = api.get(url).json()
        assert status["ingestion_status"] == "ready"
        assert status["embedding"]["can_continue"]
        assert api.get(f"/api/v1/documents/{empty_id}").json()["embedding"]["status"] == "skipped"
