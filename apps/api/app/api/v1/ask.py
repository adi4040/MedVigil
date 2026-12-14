import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db, get_paradedb
from app.models.document import EMBEDDING_DIMENSIONS
from app.schemas.ask import AskMedVigilRequest, AskMedVigilResponse, AskStreamChunk
from app.services.embeddings.provider import (
    EMBEDDING_MODEL,
    EmbeddingFailure,
    GeminiEmbedder,
    open_gemini_embedder,
)
from app.services.retrieval import (
    DEFAULT_CANDIDATE_K,
    GeminiAskGenerator,
    search_hybrid_chunks,
    stream_ask_medvigil,
    to_matched_chunk_out,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ask", tags=["Ask MedVigil"])


def get_embedder_opener() -> Callable[[], AbstractAsyncContextManager[GeminiEmbedder]]:
    """FastAPI dependency returning the async context manager for query embedding."""
    return open_gemini_embedder


def get_ask_generator() -> GeminiAskGenerator:
    """FastAPI dependency returning the configured Ask MedVigil answer generator."""
    try:
        return GeminiAskGenerator()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        )


@router.post(
    "/search",
    response_model=AskMedVigilResponse,
    summary="Hybrid Chunk Search (Dense + Sparse BM25 + RRF)",
    description=(
        "Retrieves top-20 dense pgvector chunks and top-20 ParadeDB BM25 sparse chunks, "
        "reranks them using Reciprocal Rank Fusion (RRF), and returns the top-k results."
    ),
)
async def search_ask_medvigil(
    request: AskMedVigilRequest,
    db: AsyncSession = Depends(get_db),
    paradedb: AsyncSession = Depends(get_paradedb),
    embedder_opener: Callable[[], AbstractAsyncContextManager[GeminiEmbedder]] = Depends(
        get_embedder_opener
    ),
) -> AskMedVigilResponse:
    """Embed the user query and return hybrid RRF-reranked chunks."""
    try:
        async with embedder_opener() as embedder:
            query_vector = await embedder.embed_query(request.query)
    except EmbeddingFailure as exc:
        logger.warning("Query embedding failed (%s)", exc.code)
        if exc.code in ("missing_key", "provider_auth", "rate_limited", "provider_unavailable"):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Query embedding service unavailable ({exc.code}).",
            )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Query embedding failed ({exc.code}).",
        )
    except Exception as exc:
        logger.error("Unexpected query embedding error: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate query embedding.",
        )

    try:
        matched = await search_hybrid_chunks(
            db=db,
            paradedb=paradedb,
            query_text=request.query,
            query_vector=query_vector,
            top_k=request.top_k,
            candidate_k=DEFAULT_CANDIDATE_K,
        )
    except (SQLAlchemyError, OSError) as exc:
        logger.error("Hybrid chunk retrieval failed: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Chunk retrieval service is temporarily unavailable.",
        )
    return AskMedVigilResponse(
        query=request.query,
        model=EMBEDDING_MODEL,
        dimensions=EMBEDDING_DIMENSIONS,
        chunks=[to_matched_chunk_out(item) for item in matched],
    )


@router.post(
    "/answer/stream",
    summary="Stream Grounded RAG Answer via SSE (Ask MedVigil)",
    description=(
        "Streams status updates, top-k hybrid retrieval chunks, LLM answer tokens, "
        "and cited source completion metadata over Server-Sent Events (SSE)."
    ),
    response_class=StreamingResponse,
)
async def stream_ask_answer(
    ask_request: AskMedVigilRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    paradedb: AsyncSession = Depends(get_paradedb),
    embedder_opener: Callable[[], AbstractAsyncContextManager[GeminiEmbedder]] = Depends(
        get_embedder_opener
    ),
    generator: GeminiAskGenerator = Depends(get_ask_generator),
):
    """Stream hybrid retrieval results followed by a grounded LLM answer via SSE."""

    async def event_generator():
        request_id = uuid4().hex
        stream = stream_ask_medvigil(
            query=ask_request.query,
            top_k=ask_request.top_k,
            db=db,
            paradedb=paradedb,
            embedder_opener=embedder_opener,
            generator=generator,
        )
        try:
            async for chunk in stream:
                if await request.is_disconnected():
                    logger.info("Ask stream disconnected", extra={"request_id": request_id})
                    return
                yield f"event: {chunk.event}\ndata: {chunk.model_dump_json()}\n\n"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Unexpected Ask stream failure %s: %s", request_id, exc, exc_info=True)
            err = AskStreamChunk(event="error", error="Ask MedVigil stream failed. Please retry.")
            yield f"event: {err.event}\ndata: {err.model_dump_json()}\n\n"
        finally:
            await stream.aclose()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
