"""Document chunk retrieval strategies (dense pgvector, sparse BM25, and RRF hybrid)."""

from app.services.retrieval.common import RetrievedChunk, hydrate_chunks
from app.services.retrieval.dense import (
    build_cosine_id_query,
    fetch_dense_candidates,
    search_similar_chunks,
)
from app.services.retrieval.generator import (
    GeminiAskGenerator,
    extract_cited_indices,
    format_chunks_for_prompt,
    stream_ask_medvigil,
    to_matched_chunk_out,
)
from app.services.retrieval.hybrid import (
    DEFAULT_CANDIDATE_K,
    DEFAULT_RRF_K,
    reciprocal_rank_fusion,
    search_hybrid_chunks,
)
from app.services.retrieval.sparse import (
    build_bm25_search_query,
    fetch_sparse_candidates,
    sanitize_bm25_query,
    search_sparse_chunks,
)

__all__ = [
    "DEFAULT_CANDIDATE_K",
    "DEFAULT_RRF_K",
    "GeminiAskGenerator",
    "RetrievedChunk",
    "build_bm25_search_query",
    "build_cosine_id_query",
    "extract_cited_indices",
    "fetch_dense_candidates",
    "fetch_sparse_candidates",
    "format_chunks_for_prompt",
    "hydrate_chunks",
    "reciprocal_rank_fusion",
    "sanitize_bm25_query",
    "search_hybrid_chunks",
    "search_similar_chunks",
    "search_sparse_chunks",
    "stream_ask_medvigil",
    "to_matched_chunk_out",
]
