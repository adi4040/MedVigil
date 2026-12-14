from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.retrieval.common import RetrievedChunk, hydrate_chunks
from app.services.retrieval.dense import fetch_dense_candidates
from app.services.retrieval.sparse import fetch_sparse_candidates

DEFAULT_CANDIDATE_K = 20
DEFAULT_RRF_K = 60


def reciprocal_rank_fusion(
    dense_candidates: Sequence[tuple[str, float]],
    sparse_candidates: Sequence[tuple[str, float]],
    *,
    top_k: int = 5,
    rrf_k: int = DEFAULT_RRF_K,
) -> list[tuple[str, float]]:
    """Fuse dense and sparse (chunk_id, score) lists using Reciprocal Rank Fusion (RRF)."""
    if top_k <= 0:
        return []

    rrf_scores: dict[str, float] = defaultdict(float)
    best_rank: dict[str, int] = {}

    for ranked_list in (dense_candidates, sparse_candidates):
        for rank, (chunk_id, _) in enumerate(ranked_list, start=1):
            rrf_scores[chunk_id] += 1.0 / (rrf_k + rank)
            if chunk_id not in best_rank or rank < best_rank[chunk_id]:
                best_rank[chunk_id] = rank

    ordered_ids = sorted(
        rrf_scores.keys(),
        key=lambda cid: (-rrf_scores[cid], best_rank[cid], cid),
    )

    return [(cid, round(rrf_scores[cid], 6)) for cid in ordered_ids[:top_k]]


async def search_hybrid_chunks(
    db: AsyncSession,
    paradedb: AsyncSession,
    query_text: str,
    query_vector: Sequence[float],
    *,
    top_k: int = 5,
    candidate_k: int = DEFAULT_CANDIDATE_K,
    rrf_k: int = DEFAULT_RRF_K,
) -> list[RetrievedChunk]:
    """Fetch top-candidate_k IDs from dense & sparse, fuse via RRF, then hydrate top-k."""
    dense_candidates, sparse_candidates = await asyncio.gather(
        fetch_dense_candidates(db, query_vector=query_vector, top_k=candidate_k),
        fetch_sparse_candidates(paradedb, query=query_text, top_k=candidate_k),
    )

    fused_top_ids = reciprocal_rank_fusion(
        dense_candidates,
        sparse_candidates,
        top_k=top_k,
        rrf_k=rrf_k,
    )
    return await hydrate_chunks(db, fused_top_ids, top_k=top_k, score_decimals=6)
