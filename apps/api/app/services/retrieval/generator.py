from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
import logging
import re
from typing import Optional, Sequence

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.prompts import STAGE3_SYSTEM_PROMPT, create_ask_user_prompt
from app.core.retry import RetryConfig, calculate_backoff, is_transient_error
from app.schemas.ask import AskStreamChunk, MatchedChunkOut
from app.services.embeddings.provider import EmbeddingFailure, GeminiEmbedder
from app.services.retrieval.common import RetrievedChunk
from app.services.retrieval.hybrid import DEFAULT_CANDIDATE_K, search_hybrid_chunks

logger = logging.getLogger(__name__)

_CITATION_RE = re.compile(r"\[(\d+)\]")
_INSUFFICIENT_PHRASES = (
    "insufficient evidence",
    "do not contain sufficient evidence",
    "does not contain sufficient evidence",
    "do not contain enough information",
    "does not contain enough information",
    "not mentioned in the provided",
    "not covered in the provided",
)


def to_matched_chunk_out(item: RetrievedChunk) -> MatchedChunkOut:
    """Convert internal RetrievedChunk into the public API schema."""
    return MatchedChunkOut(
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


def format_chunks_for_prompt(chunks: Sequence[RetrievedChunk]) -> str:
    """Render retrieved chunks as numbered blocks for grounded LLM synthesis."""
    blocks: list[str] = []
    for idx, chunk in enumerate(chunks, start=1):
        meta_parts = [f"Document: {chunk.document_name}"]
        if chunk.section_heading:
            meta_parts.append(f"Section: {chunk.section_heading}")
        if chunk.page_number is not None:
            meta_parts.append(f"Page: {chunk.page_number}")
        header = f"[{idx}] " + " | ".join(meta_parts)
        blocks.append(f"{header}\n{chunk.content}")
    return "\n\n---\n\n".join(blocks)


def extract_cited_indices(answer: str, max_index: int) -> list[int]:
    """Return unique 1-based chunk indices cited in the answer, in order of appearance."""
    seen: list[int] = []
    for match in _CITATION_RE.finditer(answer or ""):
        num = int(match.group(1))
        if 1 <= num <= max_index and num not in seen:
            seen.append(num)
    return seen


def is_insufficient_answer(answer: str, cited_indices: Sequence[int]) -> bool:
    """Detect whether the synthesized answer indicates missing evidence."""
    lowered = (answer or "").lower()
    if any(phrase in lowered for phrase in _INSUFFICIENT_PHRASES):
        return True
    return len(cited_indices) == 0


class GeminiAskGenerator:
    """Async Gemini streaming generator for grounded Ask MedVigil answers."""

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None):
        from google import genai

        effective_key = api_key or settings.get_effective_api_key()
        if not effective_key:
            raise ValueError(
                "Gemini API Key is required. Please set GEMINI_API_KEY or LLM_API_KEY."
            )
        self.client = genai.Client(api_key=effective_key)
        self.model = model or settings.LLM_MODEL or "gemini-3.5-flash"

    async def stream_answer(
        self,
        query: str,
        chunks: Sequence[RetrievedChunk],
        retry_config: Optional[RetryConfig] = None,
    ) -> AsyncIterator[str]:
        """Stream answer text deltas grounded strictly in the retrieved chunks."""
        from google.genai import types

        formatted = format_chunks_for_prompt(chunks)
        user_prompt = create_ask_user_prompt(query, formatted)
        retry_cfg = retry_config or RetryConfig()
        first_chunk_received = False
        last_error: Optional[Exception] = None

        for attempt in range(retry_cfg.max_retries + 1):
            try:
                response_stream = await self.client.aio.models.generate_content_stream(
                    model=self.model,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=STAGE3_SYSTEM_PROMPT,
                        temperature=0.0,
                    ),
                )
                async for chunk in response_stream:
                    text = getattr(chunk, "text", None)
                    if text:
                        first_chunk_received = True
                        yield text
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_error = exc
                if (
                    not first_chunk_received
                    and is_transient_error(exc)
                    and attempt < retry_cfg.max_retries
                ):
                    delay = calculate_backoff(attempt, retry_cfg)
                    logger.warning(
                        "[GeminiAskGenerator] Transient error before stream start (attempt %d): %s",
                        attempt + 1,
                        exc,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

        if last_error is not None:
            raise last_error


async def stream_ask_medvigil(
    *,
    query: str,
    top_k: int,
    db: AsyncSession,
    paradedb: AsyncSession,
    embedder_opener: Callable[[], AbstractAsyncContextManager[GeminiEmbedder]],
    generator: GeminiAskGenerator,
) -> AsyncIterator[AskStreamChunk]:
    """Run hybrid retrieval followed by grounded streaming answer generation."""
    yield AskStreamChunk(event="status", message="Looking into the clinical guidelines...")

    try:
        async with embedder_opener() as embedder:
            query_vector = await embedder.embed_query(query)
    except EmbeddingFailure as exc:
        logger.warning("Query embedding failed during answer stream (%s)", exc.code)
        yield AskStreamChunk(
            event="error",
            error=f"Query embedding service unavailable ({exc.code}).",
        )
        return
    except Exception as exc:
        logger.error("Unexpected embedding error during answer stream: %s", exc, exc_info=True)
        yield AskStreamChunk(event="error", error="Failed to generate query embedding.")
        return

    yield AskStreamChunk(
        event="status",
        message="Searching drug labels and reranking clinical evidence...",
    )

    try:
        matched = await search_hybrid_chunks(
            db=db,
            paradedb=paradedb,
            query_text=query,
            query_vector=query_vector,
            top_k=top_k,
            candidate_k=DEFAULT_CANDIDATE_K,
        )
    except (SQLAlchemyError, OSError) as exc:
        logger.error("Hybrid chunk retrieval failed during answer stream: %s", exc, exc_info=True)
        yield AskStreamChunk(
            event="error",
            error="Chunk retrieval service is temporarily unavailable.",
        )
        return

    matched_out = [to_matched_chunk_out(item) for item in matched]
    yield AskStreamChunk(event="retrieval", chunks=matched_out)

    if not matched:
        no_evidence = (
            "Insufficient evidence in the uploaded documents. "
            "No relevant excerpts were found to answer this question."
        )
        yield AskStreamChunk(
            event="done",
            answer=no_evidence,
            cited_chunk_indices=[],
            insufficient_evidence=True,
            model=generator.model,
        )
        return

    yield AskStreamChunk(
        event="status",
        message="Synthesizing grounded answer from retrieved evidence...",
    )

    accumulated: list[str] = []
    try:
        async for token in generator.stream_answer(query=query, chunks=matched):
            accumulated.append(token)
            yield AskStreamChunk(event="token", text=token)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("Answer generation stream failed: %s", exc, exc_info=True)
        yield AskStreamChunk(
            event="error",
            error="Failed to generate grounded answer. Retrieved evidence remains visible below.",
        )
        return

    full_answer = "".join(accumulated).strip()
    if not full_answer:
        yield AskStreamChunk(
            event="error",
            error="The model returned an empty answer.",
        )
        return

    cited_indices = extract_cited_indices(full_answer, len(matched))
    insufficient = is_insufficient_answer(full_answer, cited_indices)
    yield AskStreamChunk(
        event="done",
        answer=full_answer,
        cited_chunk_indices=cited_indices,
        insufficient_evidence=insufficient,
        model=generator.model,
    )
