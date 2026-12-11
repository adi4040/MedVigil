import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.models.document import EMBEDDING_DIMENSIONS
from app.schemas.ask import AskMedVigilRequest, AskMedVigilResponse, MatchedChunkOut
from app.services.embeddings.provider import (
    EMBEDDING_MODEL,
    EmbeddingFailure,
    GeminiEmbedder,
    open_gemini_embedder,
)
from app.services.embeddings.search import search_similar_chunks

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ask", tags=["Ask MedVigil"])


def get_embedder_opener() -> Callable[[], AbstractAsyncContextManager[GeminiEmbedder]]:
    """FastAPI dependency returning the async context manager for query embedding."""
    return open_gemini_embedder


@router.post(
    "/search",
    response_model=AskMedVigilResponse,
    summary="Cosine Similarity Chunk Search (Ask MedVigil)",
    description=(
        "Generates a query embedding using the document embedding model and dimensions, "
        "then returns the top-k document chunks ranked by cosine similarity."
    ),
)
async def search_ask_medvigil(
    request: AskMedVigilRequest,
    db: AsyncSession = Depends(get_db),
    embedder_opener: Callable[[], AbstractAsyncContextManager[GeminiEmbedder]] = Depends(
        get_embedder_opener
    ),
) -> AskMedVigilResponse:
    """Embed the user query and return the most similar document chunks."""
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

    matched = await search_similar_chunks(db, query_vector=query_vector, top_k=request.top_k)
    return AskMedVigilResponse(
        query=request.query,
        model=EMBEDDING_MODEL,
        dimensions=EMBEDDING_DIMENSIONS,
        chunks=[
            MatchedChunkOut(
                chunk_id=item.chunk_id,
                document_id=item.document_id,
                document_name=item.document_name,
                document_title=item.document_title,
                section_heading=item.section_heading,
                page_number=item.page_number,
                chunk_index=item.chunk_index,
                similarity=item.similarity,
                content=item.content,
            )
            for item in matched
        ],
    )
