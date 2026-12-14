from __future__ import annotations

import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.retrieval.common import RetrievedChunk, hydrate_chunks

# Strip Tantivy/pg_search query-parser operators so clinical queries with symbols
# (e.g. "> 15", "23/120", "1-800-222-1222", "?") cannot trigger syntax errors.
# Apostrophes are included because pg_search rejects unpaired quotes outright
# (e.g. "gabapentin's" -> "could not parse query string").
_BM25_OPERATOR_RE = re.compile(r"[+\-=&|><!(){}\[\]^\"'`~*?:\\/,;%‘’“”]+")
# Drop English possessives first so "gabapentin's" becomes "gabapentin" rather
# than the stray tokens "gabapentin s".
_BM25_POSSESSIVE_RE = re.compile(r"['’]s\b", re.IGNORECASE)


def sanitize_bm25_query(query: str) -> str:
    """Normalize arbitrary user text into safe whitespace-separated BM25 search tokens."""
    cleaned = _BM25_POSSESSIVE_RE.sub("", (query or "").strip())
    cleaned = _BM25_OPERATOR_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def build_bm25_search_query():
    """Return the parameterized ParadeDB pg_search BM25 query over document_chunks."""
    return text(
        """
        SELECT id, paradedb.score(id) AS bm25_score
        FROM document_chunks
        WHERE content @@@ :query
        ORDER BY bm25_score DESC
        LIMIT :limit
        """
    )


async def fetch_sparse_candidates(
    paradedb: AsyncSession,
    query: str,
    top_k: int = 20,
) -> list[tuple[str, float]]:
    """Query ParadeDB's BM25 index and return ordered (chunk_id, bm25_score) pairs."""
    clean_query = sanitize_bm25_query(query)
    if not clean_query or top_k <= 0:
        return []

    stmt = build_bm25_search_query()
    rows = (await paradedb.execute(stmt, {"query": clean_query, "limit": top_k})).all()
    return [(str(chunk_id), float(score or 0.0)) for chunk_id, score in rows]


async def search_sparse_chunks(
    paradedb: AsyncSession,
    db: AsyncSession,
    query: str,
    top_k: int = 20,
) -> list[RetrievedChunk]:
    """Independent ParadeDB BM25 sparse retrieval with primary-DB metadata hydration."""
    candidates = await fetch_sparse_candidates(paradedb, query=query, top_k=top_k)
    return await hydrate_chunks(db, candidates, top_k=top_k)
