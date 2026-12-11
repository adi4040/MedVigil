from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from google.genai import types
import pytest
from sqlalchemy.dialects import postgresql

from app.api.v1.ask import get_embedder_opener
from app.db.session import get_db
from app.main import app
from app.models.document import EMBEDDING_DIMENSIONS, DocumentChunk
from app.services.embeddings import provider
from app.services.embeddings.search import (
    RetrievedChunk,
    build_cosine_search_query,
    search_similar_chunks,
)


def _unit_vector(first: float, second: float = 0.0) -> list[float]:
    vec = [0.0] * EMBEDDING_DIMENSIONS
    vec[0] = first
    if EMBEDDING_DIMENSIONS > 1:
        vec[1] = second
    return vec


def test_build_cosine_search_query_uses_pgvector_cosine_operator():
    stmt = build_cosine_search_query(query_vector=_unit_vector(1.0), top_k=5)
    sql = str(stmt.compile(dialect=postgresql.dialect()))

    assert "<=>" in sql
    assert "document_contents.ingestion_status" in sql
    assert "document_chunks.embedding IS NOT NULL" in sql
    assert "ORDER BY distance ASC" in sql
    assert "LIMIT" in sql


@pytest.mark.asyncio
async def test_search_similar_chunks_executes_pgvector_query_and_maps_distance():
    chunk1 = DocumentChunk(
        id="chunk-1",
        content_id="content-1",
        chunk_index=0,
        page_number=4,
        section_heading="2.3 Dosage in Renal Impairment",
        content="Adjust dose for CrCl < 60 mL/min and post-hemodialysis.",
        token_count=12,
        metadata_json={"document_title": "NEURONTIN (gabapentin)"},
    )
    chunk2 = DocumentChunk(
        id="chunk-2",
        content_id="content-1",
        chunk_index=1,
        page_number=7,
        section_heading="5.1 Warnings",
        content="Monitor patients for somnolence and dizziness.",
        token_count=9,
        metadata_json={"source": "fallback_name.pdf"},
    )

    fake_result = SimpleNamespace(
        all=lambda: [
            (chunk1, "doc-1", "neurontin_label.pdf", 0.05),
            (chunk2, "doc-1", None, 0.35),
        ]
    )
    fake_db = SimpleNamespace(execute=AsyncMock(return_value=fake_result))

    results = await search_similar_chunks(fake_db, query_vector=_unit_vector(1.0), top_k=2)

    assert fake_db.execute.await_count == 1
    executed_sql = str(fake_db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "<=>" in executed_sql

    assert len(results) == 2
    assert results[0].document_name == "neurontin_label.pdf"
    assert results[0].document_title == "NEURONTIN (gabapentin)"
    assert results[0].section_heading == "2.3 Dosage in Renal Impairment"
    assert results[0].similarity == pytest.approx(0.95)
    assert results[1].document_name == "fallback_name.pdf"
    assert results[1].similarity == pytest.approx(0.65)


def test_ask_search_endpoint_embeds_query_and_returns_pgvector_matches(monkeypatch):
    monkeypatch.setattr(provider._pacer, "wait", AsyncMock())
    embed_calls = []
    search_calls = []

    @asynccontextmanager
    async def fake_opener():
        async def fake_embed_content(*, model, contents, config):
            embed_calls.append((model, contents, config.output_dimensionality))
            return types.EmbedContentResponse(
                embeddings=[types.ContentEmbedding(values=_unit_vector(1.0, 0.0))]
            )

        yield provider.GeminiEmbedder(
            SimpleNamespace(models=SimpleNamespace(embed_content=fake_embed_content))
        )

    async def fake_search(db, query_vector, top_k=5):
        search_calls.append((len(query_vector), top_k))
        return [
            RetrievedChunk(
                chunk_id="chunk-1",
                document_id="doc-1",
                document_name="neurontin_label.pdf",
                document_title="NEURONTIN (gabapentin)",
                section_heading="2.3 Dosage in Renal Impairment",
                page_number=4,
                chunk_index=0,
                similarity=0.95,
                content="Adjust dose for CrCl < 60 mL/min and post-hemodialysis.",
            )
        ]

    async def fake_db():
        yield SimpleNamespace()

    monkeypatch.setattr("app.api.v1.ask.search_similar_chunks", fake_search)
    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_embedder_opener] = lambda: fake_opener

    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/ask/search",
                json={"query": "  renal dosing for gabapentin  ", "top_k": 3},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["query"] == "renal dosing for gabapentin"
    assert payload["model"] == provider.EMBEDDING_MODEL
    assert payload["dimensions"] == EMBEDDING_DIMENSIONS
    assert embed_calls == [
        (provider.EMBEDDING_MODEL, "renal dosing for gabapentin", EMBEDDING_DIMENSIONS)
    ]
    assert search_calls == [(EMBEDDING_DIMENSIONS, 3)]
    assert payload["chunks"][0]["document_name"] == "neurontin_label.pdf"
    assert payload["chunks"][0]["section_heading"] == "2.3 Dosage in Renal Impairment"
    assert payload["chunks"][0]["similarity"] == pytest.approx(0.95)


def test_ask_search_rejects_blank_query_and_handles_missing_api_key():
    async def fake_db():
        yield SimpleNamespace()

    @asynccontextmanager
    async def missing_key_opener():
        raise provider.EmbeddingFailure("missing_key", fatal=True)
        yield  # pragma: no cover

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_embedder_opener] = lambda: missing_key_opener

    try:
        with TestClient(app) as client:
            blank_resp = client.post("/api/v1/ask/search", json={"query": "   "})
            assert blank_resp.status_code == 422

            key_resp = client.post("/api/v1/ask/search", json={"query": "gabapentin dosing"})
            assert key_resp.status_code == 503
            assert "missing_key" in key_resp.json()["detail"]
    finally:
        app.dependency_overrides.clear()
