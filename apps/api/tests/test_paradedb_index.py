from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db import paradedb_index


def test_build_create_index_sql_is_idempotent_and_uses_bm25():
    sql = paradedb_index.build_create_index_sql("document_chunks_bm25_idx")

    assert "CREATE INDEX IF NOT EXISTS" in sql
    assert "USING bm25 (id, content)" in sql
    assert "WITH (key_field = 'id')" in sql


def test_index_name_rejects_invalid_identifier(monkeypatch):
    monkeypatch.setattr(paradedb_index.settings, "PARADEDB_BM25_INDEX_NAME", "bad name;")

    with pytest.raises(ValueError):
        paradedb_index.index_name()


def test_build_create_index_sql_rejects_invalid_identifier():
    with pytest.raises(ValueError):
        paradedb_index.build_create_index_sql("bad;drop")


@pytest.mark.asyncio
async def test_ensure_bm25_index_executes_extension_and_index():
    session = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())

    await paradedb_index.ensure_bm25_index(session)

    assert session.execute.await_count == 2
    statements = [call.args[0].text for call in session.execute.await_args_list]
    assert statements[0] == "CREATE EXTENSION IF NOT EXISTS pg_search"
    assert "CREATE INDEX IF NOT EXISTS" in statements[1]
    assert "USING bm25 (id, content)" in statements[1]
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_bm25_index_status_maps_columns(monkeypatch):
    monkeypatch.setattr(
        paradedb_index.settings, "PARADEDB_BM25_INDEX_NAME", "document_chunks_bm25_idx"
    )
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(one=lambda: (True, False)))
    )

    status = await paradedb_index.bm25_index_status(session)

    assert status == {"extension": True, "index": False}
    assert session.execute.await_args.args[1] == {"index_name": "document_chunks_bm25_idx"}
