from __future__ import annotations

from typing import Any, Sequence

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import DocumentChunk, DocumentContent
from app.services.retrieval.common import RetrievedChunk, hydrate_chunks


def build_cosine_id_query(query_vector: Sequence[float], top_k: int = 20) -> Select[Any]:
    """Build an ID-only pgvector cosine-distance query over ingested and embedded chunks."""
    query_list = [float(x) for x in query_vector]
    distance_expr = DocumentChunk.embedding.cosine_distance(query_list).label("distance")

    return (
        select(DocumentChunk.id, distance_expr)
        .join(DocumentContent, DocumentChunk.content_id == DocumentContent.id)
        .where(
            DocumentContent.ingestion_status == "ready",
            DocumentChunk.embedding.is_not(None),
        )
        .order_by(distance_expr.asc(), DocumentChunk.chunk_index.asc())
        .limit(top_k)
    )


async def fetch_dense_candidates(
    db: AsyncSession,
    query_vector: Sequence[float],
    top_k: int = 20,
) -> list[tuple[str, float]]:
    """Return ordered (chunk_id, cosine_similarity) pairs without hydrating full chunk rows."""
    if top_k <= 0:
        return []

    stmt = build_cosine_id_query(query_vector=query_vector, top_k=top_k)
    rows = (await db.execute(stmt)).all()
    candidates: list[tuple[str, float]] = []
    for chunk_id, distance in rows:
        similarity = max(-1.0, min(1.0, 1.0 - float(distance))) if distance is not None else 0.0
        candidates.append((str(chunk_id), similarity))
    return candidates


async def search_similar_chunks(
    db: AsyncSession,
    query_vector: Sequence[float],
    top_k: int = 5,
) -> list[RetrievedChunk]:
    """Return top-k hydrated document chunks ordered by pgvector cosine similarity."""
    candidates = await fetch_dense_candidates(db, query_vector=query_vector, top_k=top_k)
    return await hydrate_chunks(db, candidates, top_k=top_k)
