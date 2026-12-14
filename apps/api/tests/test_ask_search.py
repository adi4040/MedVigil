from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from google.genai import types
import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

from app.api.v1.ask import get_ask_generator, get_embedder_opener
from app.core.prompts import STAGE3_SYSTEM_PROMPT
from app.db.session import get_db, get_paradedb
from app.main import app
from app.models.document import EMBEDDING_DIMENSIONS, DocumentChunk
from app.services.embeddings import provider
from app.services.retrieval import (
    RetrievedChunk,
    build_bm25_search_query,
    build_cosine_id_query,
    extract_cited_indices,
    fetch_dense_candidates,
    format_chunks_for_prompt,
    reciprocal_rank_fusion,
    sanitize_bm25_query,
    search_hybrid_chunks,
    search_similar_chunks,
    search_sparse_chunks,
)


def _unit_vector(first: float, second: float = 0.0) -> list[float]:
    vec = [0.0] * EMBEDDING_DIMENSIONS
    vec[0] = first
    if EMBEDDING_DIMENSIONS > 1:
        vec[1] = second
    return vec


def test_build_cosine_id_query_selects_only_id_and_uses_pgvector():
    stmt = build_cosine_id_query(query_vector=_unit_vector(1.0), top_k=20)
    sql = str(stmt.compile(dialect=postgresql.dialect()))

    assert list(stmt.selected_columns.keys()) == ["id", "distance"]
    assert "<=>" in sql
    assert "document_contents.ingestion_status" in sql
    assert "document_chunks.embedding IS NOT NULL" in sql
    assert "ORDER BY distance ASC" in sql
    assert "LIMIT" in sql


@pytest.mark.asyncio
async def test_fetch_dense_candidates_and_search_similar_chunks_hydrate():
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

    id_result = SimpleNamespace(all=lambda: [("chunk-1", 0.05), ("chunk-2", 0.35)])
    hydrate_result = SimpleNamespace(
        all=lambda: [
            (chunk2, "doc-1", None),
            (chunk1, "doc-1", "neurontin_label.pdf"),
        ]
    )
    fake_db = SimpleNamespace(execute=AsyncMock(side_effect=[id_result, hydrate_result]))

    results = await search_similar_chunks(fake_db, query_vector=_unit_vector(1.0), top_k=2)

    assert fake_db.execute.await_count == 2
    first_stmt = fake_db.execute.await_args_list[0].args[0]
    first_sql = str(first_stmt.compile(dialect=postgresql.dialect()))
    assert "<=>" in first_sql
    assert list(first_stmt.selected_columns.keys()) == ["id", "distance"]

    assert len(results) == 2
    assert results[0].document_name == "neurontin_label.pdf"
    assert results[0].document_title == "NEURONTIN (gabapentin)"
    assert results[0].section_heading == "2.3 Dosage in Renal Impairment"
    assert results[0].similarity == pytest.approx(0.95)
    assert results[1].document_name == "fallback_name.pdf"
    assert results[1].similarity == pytest.approx(0.65)


def test_ask_search_endpoint_runs_hybrid_rrf_with_candidate_k_20(monkeypatch):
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

    async def fake_hybrid_search(*, db, paradedb, query_text, query_vector, top_k=5, candidate_k=20):
        search_calls.append((query_text, len(query_vector), top_k, candidate_k))
        return [
            RetrievedChunk(
                chunk_id="chunk-1",
                document_id="doc-1",
                document_name="neurontin_label.pdf",
                document_title="NEURONTIN (gabapentin)",
                section_heading="2.3 Dosage in Renal Impairment",
                page_number=4,
                chunk_index=0,
                similarity=0.032787,
                content="Adjust dose for CrCl < 60 mL/min and post-hemodialysis.",
            )
        ]

    async def fake_db():
        yield SimpleNamespace()

    monkeypatch.setattr("app.api.v1.ask.search_hybrid_chunks", fake_hybrid_search)
    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_paradedb] = fake_db
    app.dependency_overrides[get_embedder_opener] = lambda: fake_opener

    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/ask/search",
                json={"query": "  renal dosing for gabapentin  ", "top_k": 5},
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
    assert search_calls == [("renal dosing for gabapentin", EMBEDDING_DIMENSIONS, 5, 20)]
    assert payload["chunks"][0]["document_name"] == "neurontin_label.pdf"
    assert payload["chunks"][0]["section_heading"] == "2.3 Dosage in Renal Impairment"
    assert payload["chunks"][0]["similarity"] == pytest.approx(0.032787)


def test_ask_search_rejects_blank_query_and_handles_unavailable_backends(monkeypatch):
    async def fake_db():
        yield SimpleNamespace()

    @asynccontextmanager
    async def missing_key_opener():
        raise provider.EmbeddingFailure("missing_key", fatal=True)
        yield  # pragma: no cover

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_paradedb] = fake_db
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

    @asynccontextmanager
    async def ok_opener():
        yield SimpleNamespace(embed_query=AsyncMock(return_value=_unit_vector(1.0)))

    async def broken_hybrid(**kwargs):
        raise OperationalError("SELECT 1", {}, Exception("paradedb down"))

    monkeypatch.setattr("app.api.v1.ask.search_hybrid_chunks", broken_hybrid)
    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_paradedb] = fake_db
    app.dependency_overrides[get_embedder_opener] = lambda: ok_opener
    try:
        with TestClient(app) as client:
            db_err = client.post("/api/v1/ask/search", json={"query": "gabapentin dosing"})
            assert db_err.status_code == 503
    finally:
        app.dependency_overrides.clear()


def test_sanitize_bm25_query_and_sparse_search_hydration():
    assert (
        sanitize_bm25_query("5.8 gabapentin CLCr > 15 (23/120) 1-800-222-1222?")
        == "5.8 gabapentin CLCr 15 23 120 1 800 222 1222"
    )
    assert sanitize_bm25_query("??? ---") == ""
    assert sanitize_bm25_query("gabapentin's oral bioavailability, 3,600 mg/day") == (
        "gabapentin oral bioavailability 3 600 mg day"
    )
    assert sanitize_bm25_query("patients' labs") == "patients labs"

    bm25_sql = str(build_bm25_search_query())
    assert "@@@" in bm25_sql
    assert "paradedb.score(id)" in bm25_sql


@pytest.mark.asyncio
async def test_search_sparse_chunks_preserves_bm25_order_and_hydrates_from_primary_db():
    chunk_a = DocumentChunk(
        id="chunk-a",
        content_id="content-1",
        chunk_index=3,
        page_number=6,
        section_heading="5.8 Neuropsychiatric",
        content="5.8 hyperkinesia and thought disorder.",
        token_count=7,
    )
    chunk_b = DocumentChunk(
        id="chunk-b",
        content_id="content-2",
        chunk_index=1,
        page_number=2,
        section_heading="7.4 Interactions",
        content="Sulfosalicylic acid urine protein test.",
        token_count=6,
    )

    fake_paradedb = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(all=lambda: [("chunk-b", 9.25), ("chunk-a", 4.5)])
        )
    )
    # Primary DB returns rows in arbitrary order; sparse search must keep ParadeDB BM25 order.
    fake_db = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                all=lambda: [
                    (chunk_a, "doc-1", "gabapentin.pdf"),
                    (chunk_b, "doc-2", "gabapentin.pdf"),
                ]
            )
        )
    )

    results = await search_sparse_chunks(
        paradedb=fake_paradedb,
        db=fake_db,
        query="sulfosalicylic acid > 5.8?",
        top_k=20,
    )

    assert [r.chunk_id for r in results] == ["chunk-b", "chunk-a"]
    assert results[0].similarity == pytest.approx(9.25)
    assert results[0].document_name == "gabapentin.pdf"
    assert results[0].section_heading == "7.4 Interactions"
    assert fake_paradedb.execute.await_args.args[1] == {
        "query": "sulfosalicylic acid 5.8",
        "limit": 20,
    }


def test_reciprocal_rank_fusion_combines_id_ranks_and_limits_top_5():
    dense = [("d1", 0.9), ("shared", 0.8), ("d3", 0.7), ("d4", 0.6), ("d5", 0.5), ("d6", 0.4)]
    sparse = [("s1", 12.0), ("s2", 10.0), ("shared", 8.0), ("s4", 6.0)]

    fused = reciprocal_rank_fusion(dense, sparse, top_k=5, rrf_k=60)

    assert len(fused) == 5
    # "shared" is rank 2 in dense + rank 3 in sparse -> highest combined RRF score.
    assert fused[0][0] == "shared"
    expected_shared_score = round((1.0 / 62) + (1.0 / 63), 6)
    assert fused[0][1] == pytest.approx(expected_shared_score)
    assert {fused[1][0], fused[2][0]} == {"d1", "s1"}


@pytest.mark.asyncio
async def test_search_hybrid_chunks_fuses_top_20_ids_first_and_hydrates_only_top_5(monkeypatch):
    def _chunk(cid: str, idx: int, score: float) -> RetrievedChunk:
        return RetrievedChunk(
            chunk_id=cid,
            document_id="doc-1",
            document_name="gabapentin.pdf",
            document_title="Gabapentin",
            section_heading="2.3 Renal",
            page_number=2,
            chunk_index=idx,
            similarity=score,
            content=f"chunk {cid}",
        )

    dense_calls = []
    sparse_calls = []
    hydrate_calls = []

    async def fake_dense_candidates(db, query_vector, top_k=20):
        dense_calls.append(top_k)
        return [(f"c{i}", 0.9 - i * 0.01) for i in range(20)]

    async def fake_sparse_candidates(paradedb, query, top_k=20):
        sparse_calls.append((query, top_k))
        # Overlap on c5 (dense rank 6, sparse rank 1) plus a new chunk s_only (sparse rank 2).
        return [("c5", 12.0), ("s_only", 11.0)]

    async def fake_hydrate(db, candidates, top_k=5, *, score_decimals=4):
        hydrate_calls.append(([cid for cid, _ in candidates], top_k, score_decimals))
        return [_chunk(cid, idx, score) for idx, (cid, score) in enumerate(candidates)]

    monkeypatch.setattr("app.services.retrieval.hybrid.fetch_dense_candidates", fake_dense_candidates)
    monkeypatch.setattr("app.services.retrieval.hybrid.fetch_sparse_candidates", fake_sparse_candidates)
    monkeypatch.setattr("app.services.retrieval.hybrid.hydrate_chunks", fake_hydrate)

    fused = await search_hybrid_chunks(
        db=SimpleNamespace(),
        paradedb=SimpleNamespace(),
        query_text="gabapentin 200 to 700",
        query_vector=_unit_vector(1.0),
        top_k=5,
        candidate_k=20,
    )

    assert dense_calls == [20]
    assert sparse_calls == [("gabapentin 200 to 700", 20)]
    # Only the final top-5 fused IDs are sent to primary Postgres hydration.
    assert len(hydrate_calls) == 1
    hydrated_ids, hydrated_top_k, decimals = hydrate_calls[0]
    assert len(hydrated_ids) == 5
    assert hydrated_top_k == 5
    assert decimals == 6
    assert hydrated_ids[0] == "c5"
    assert len(fused) == 5
    assert fused[0].chunk_id == "c5"


def _parse_sse_events(body_text: str) -> list[dict]:
    import json

    events = []
    for block in body_text.strip().split("\n\n"):
        if not block.strip():
            continue
        for line in block.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


def test_stage3_prompt_and_citation_helpers():
    assert "NEVER INVENT CLINICAL INFORMATION" in STAGE3_SYSTEM_PROMPT
    assert "AVOID UNSUPPORTED CLINICAL RECOMMENDATIONS" in STAGE3_SYSTEM_PROMPT

    chunk = RetrievedChunk(
        chunk_id="c1",
        document_id="doc-1",
        document_name="Gabapentin.pdf",
        document_title="Gabapentin",
        section_heading="2.3 Renal Impairment",
        page_number=2,
        chunk_index=0,
        similarity=0.032,
        content="For CrCl 20 mL/min, daily dose range is 200 to 700 mg/day.",
    )
    formatted = format_chunks_for_prompt([chunk])
    assert "[1] Document: Gabapentin.pdf | Section: 2.3 Renal Impairment | Page: 2" in formatted
    assert "200 to 700 mg/day" in formatted
    assert extract_cited_indices("Range is 200-700 mg/day [1]. Also ignore [9]. [1]", max_index=1) == [1]


def test_ask_answer_stream_streams_status_retrieval_tokens_and_done(monkeypatch):
    @asynccontextmanager
    async def ok_opener():
        yield SimpleNamespace(embed_query=AsyncMock(return_value=_unit_vector(1.0)))

    async def fake_hybrid_search(**kwargs):
        return [
            RetrievedChunk(
                chunk_id="chunk-1",
                document_id="doc-1",
                document_name="Gabapentin.pdf",
                document_title="Gabapentin",
                section_heading="2.3 Dosage in Renal Impairment",
                page_number=2,
                chunk_index=0,
                similarity=0.032787,
                content="Supplemental post-hemodialysis dose required.",
            )
        ]

    class FakeGenerator:
        model = "gemini-3.5-flash"

        async def stream_answer(self, *, query, chunks):
            assert len(chunks) == 1
            yield "Patients on hemodialysis require "
            yield "a supplemental post-hemodialysis dose [1]."

    async def fake_db():
        yield SimpleNamespace()

    monkeypatch.setattr("app.services.retrieval.generator.search_hybrid_chunks", fake_hybrid_search)
    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_paradedb] = fake_db
    app.dependency_overrides[get_embedder_opener] = lambda: ok_opener
    app.dependency_overrides[get_ask_generator] = lambda: FakeGenerator()

    try:
        with TestClient(app) as client:
            with client.stream(
                "POST",
                "/api/v1/ask/answer/stream",
                json={"query": "gabapentin hemodialysis dose", "top_k": 5},
            ) as resp:
                assert resp.status_code == 200
                assert "text/event-stream" in resp.headers["content-type"]
                body = resp.read().decode("utf-8")
    finally:
        app.dependency_overrides.clear()

    events = _parse_sse_events(body)
    event_types = [evt["event"] for evt in events]
    assert event_types == ["status", "status", "retrieval", "status", "token", "token", "done"]
    assert "Looking into the clinical guidelines" in events[0]["message"]
    assert events[2]["chunks"][0]["document_name"] == "Gabapentin.pdf"
    assert events[-1]["cited_chunk_indices"] == [1]
    assert events[-1]["insufficient_evidence"] is False
    assert "[1]" in events[-1]["answer"]


def test_ask_answer_stream_abstains_without_llm_when_no_chunks_found(monkeypatch):
    @asynccontextmanager
    async def ok_opener():
        yield SimpleNamespace(embed_query=AsyncMock(return_value=_unit_vector(1.0)))

    async def fake_empty_search(**kwargs):
        return []

    class ForbiddenGenerator:
        model = "gemini-3.5-flash"

        async def stream_answer(self, *, query, chunks):
            raise AssertionError("LLM should not be called when retrieval returns no chunks")
            yield ""  # pragma: no cover

    async def fake_db():
        yield SimpleNamespace()

    monkeypatch.setattr("app.services.retrieval.generator.search_hybrid_chunks", fake_empty_search)
    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_paradedb] = fake_db
    app.dependency_overrides[get_embedder_opener] = lambda: ok_opener
    app.dependency_overrides[get_ask_generator] = lambda: ForbiddenGenerator()

    try:
        with TestClient(app) as client:
            with client.stream(
                "POST",
                "/api/v1/ask/answer/stream",
                json={"query": "unknown drug", "top_k": 5},
            ) as resp:
                assert resp.status_code == 200
                events = _parse_sse_events(resp.read().decode("utf-8"))
    finally:
        app.dependency_overrides.clear()

    assert [evt["event"] for evt in events] == ["status", "status", "retrieval", "done"]
    assert events[-1]["insufficient_evidence"] is True
    assert events[-1]["cited_chunk_indices"] == []
    assert "Insufficient evidence" in events[-1]["answer"]


def test_is_insufficient_answer_detects_missing_citations_and_abstention_phrases():
    from app.services.retrieval.generator import is_insufficient_answer

    assert is_insufficient_answer("Insufficient evidence in the uploaded documents.", [1]) is True
    assert is_insufficient_answer("The label does not contain enough information.", []) is True
    assert is_insufficient_answer("Give 300 mg/day without citing.", []) is True
    assert is_insufficient_answer("Give 300 mg/day [1].", [1]) is False


@pytest.mark.asyncio
async def test_gemini_ask_generator_retries_transient_error_before_first_token(monkeypatch):
    from app.core.retry import RetryConfig
    from app.services.retrieval.generator import GeminiAskGenerator

    sleep_mock = AsyncMock()
    monkeypatch.setattr("app.services.retrieval.generator.asyncio.sleep", sleep_mock)

    calls = 0

    async def fake_generate_stream(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("temporary timeout")

        async def _gen():
            yield SimpleNamespace(text="200 to 700 mg/day [1].")

        return _gen()

    gen = GeminiAskGenerator.__new__(GeminiAskGenerator)
    gen.model = "gemini-3.5-flash"
    gen.client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=fake_generate_stream))
    )

    chunk = RetrievedChunk(
        chunk_id="c1",
        document_id="doc-1",
        document_name="Gabapentin.pdf",
        document_title="Gabapentin",
        section_heading="2.3 Renal",
        page_number=2,
        chunk_index=0,
        similarity=0.032,
        content="CrCl >15-29: 200 to 700 mg/day.",
    )
    tokens = []
    async for tok in gen.stream_answer(
        "dose?", [chunk], retry_config=RetryConfig(max_retries=1, base_delay=0.5)
    ):
        tokens.append(tok)

    assert calls == 2
    assert sleep_mock.await_count == 1
    assert "".join(tokens) == "200 to 700 mg/day [1]."


def test_ask_answer_stream_emits_error_when_embedding_fails():
    @asynccontextmanager
    async def failing_opener():
        raise provider.EmbeddingFailure("missing_key", fatal=True)
        yield  # pragma: no cover

    async def fake_db():
        yield SimpleNamespace()

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_paradedb] = fake_db
    app.dependency_overrides[get_embedder_opener] = lambda: failing_opener
    app.dependency_overrides[get_ask_generator] = lambda: SimpleNamespace(model="gemini-3.5-flash")

    try:
        with TestClient(app) as client:
            with client.stream(
                "POST",
                "/api/v1/ask/answer/stream",
                json={"query": "gabapentin dosing", "top_k": 5},
            ) as resp:
                assert resp.status_code == 200
                events = _parse_sse_events(resp.read().decode("utf-8"))
    finally:
        app.dependency_overrides.clear()

    assert [evt["event"] for evt in events] == ["status", "error"]
    assert "missing_key" in events[1]["error"]


def test_answer_eval_scoring_and_case_loading():
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    from evaluation.answer_eval import load_answer_cases, parse_sse_events, score_answer_case

    cases = load_answer_cases(repo_root / "evaluation" / "answer_cases.json")
    assert len(cases) == 10
    assert any(c.expected_insufficient for c in cases)

    good = score_answer_case(
        cases[0],
        retrieved_ids=["94d963c6-0a5e-434d-a5f5-790387945d78"],
        answer="The listed range is 200 to 700 mg/day [1].",
        cited_indices=[1],
        insufficient_evidence=False,
    )
    assert good["passed"] is True

    hallucinated_abstention = score_answer_case(
        cases[-1],
        retrieved_ids=[],
        answer="Give 15 mg/kg IV every 6 hours.",
        cited_indices=[],
        insufficient_evidence=False,
    )
    assert hallucinated_abstention["passed"] is False
    assert hallucinated_abstention["abstention_match"] is False
    assert hallucinated_abstention["matched_forbidden_terms"] == ["mg/kg"]

    parsed = parse_sse_events('event: done\ndata: {"event":"done","answer":"ok"}\n\n')
    assert parsed == [{"event": "done", "answer": "ok"}]
