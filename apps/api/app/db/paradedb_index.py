"""Idempotent provisioning and health checks for the ParadeDB BM25 index.

The ParadeDB replica is populated by PostgreSQL logical replication, which copies
tables and rows but *not* indexes. This module ensures the ``pg_search``
extension and the BM25 index that :mod:`app.services.retrieval.sparse` depends on
exist, and reports whether they are present for readiness checks.
"""

from __future__ import annotations

import argparse
import asyncio
import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings

BM25_TABLE_NAME = "document_chunks"
BM25_KEY_FIELD = "id"
BM25_TEXT_FIELD = "content"

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

CREATE_EXTENSION_SQL = "CREATE EXTENSION IF NOT EXISTS pg_search"

STATUS_SQL = text(
    """
    SELECT
        EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_search') AS has_extension,
        EXISTS (
            SELECT 1 FROM pg_class
            WHERE relname = :index_name AND relkind = 'i'
        ) AS has_index
    """
)


def index_name() -> str:
    """Return the validated BM25 index name from settings."""
    name = settings.PARADEDB_BM25_INDEX_NAME.strip()
    if not _IDENTIFIER_RE.match(name):
        raise ValueError(f"Invalid PARADEDB_BM25_INDEX_NAME: {name!r}")
    return name


def build_create_index_sql(name: str | None = None) -> str:
    """Return idempotent DDL for the ParadeDB BM25 index over chunk content."""
    resolved = name or index_name()
    if not _IDENTIFIER_RE.match(resolved):
        raise ValueError(f"Invalid BM25 index name: {resolved!r}")
    return (
        f'CREATE INDEX IF NOT EXISTS "{resolved}" '
        f"ON {BM25_TABLE_NAME} USING bm25 ({BM25_KEY_FIELD}, {BM25_TEXT_FIELD}) "
        f"WITH (key_field = '{BM25_KEY_FIELD}')"
    )


async def ensure_bm25_index(session: AsyncSession) -> None:
    """Install the extension and BM25 index; safe to run repeatedly."""
    await session.execute(text(CREATE_EXTENSION_SQL))
    await session.execute(text(build_create_index_sql()))
    await session.commit()


async def bm25_index_status(session: AsyncSession) -> dict[str, bool]:
    """Return whether the pg_search extension and the BM25 index are present."""
    row = (await session.execute(STATUS_SQL, {"index_name": index_name()})).one()
    return {"extension": bool(row[0]), "index": bool(row[1])}


def _report(status: dict[str, bool]) -> None:
    missing = [key for key, present in status.items() if not present]
    if missing:
        print(f"ParadeDB BM25 not ready; missing: {', '.join(missing)}.")
    else:
        print(f"ParadeDB BM25 ready: extension present, index {index_name()!r} present.")


async def _run() -> None:
    from app.db.session import get_paradedb_session_factory

    async with get_paradedb_session_factory()() as session:
        await ensure_bm25_index(session)
        status = await bm25_index_status(session)
    _report(status)
    if not all(status.values()):
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    asyncio.run(_run())


if __name__ == "__main__":
    main()
