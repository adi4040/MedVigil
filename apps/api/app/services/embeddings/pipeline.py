import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
import logging

from app.core.config import settings
from app.services.embeddings.provider import EmbeddingFailure, GeminiEmbedder, open_gemini_embedder
from app.services.embeddings.store import ChunkToEmbed, EmbeddingJobStore


logger = logging.getLogger(__name__)
HEARTBEAT_SECONDS = 3


async def _embed_batch(
    store: EmbeddingJobStore, embedder: GeminiEmbedder, batch: list[ChunkToEmbed]
) -> list[EmbeddingFailure] | None:
    retry_code = None
    failures = []

    def report_retry(code: str) -> None:
        nonlocal retry_code
        retry_code = code

    async def embed_chunk(chunk: ChunkToEmbed):
        try:
            return (chunk.id, await embedder.embed(chunk.title, chunk.content, report_retry)), None
        except EmbeddingFailure as exc:
            return None, exc

    tasks = {asyncio.create_task(embed_chunk(chunk)) for chunk in batch}
    pending = tasks
    try:
        while pending:
            done, pending = await asyncio.wait(pending, timeout=HEARTBEAT_SECONDS)
            vectors = []
            for task in done:
                vector, failure = task.result()
                if vector is not None:
                    vectors.append(vector)
                if failure is not None:
                    failures.append(failure)

            # Commit partial progress periodically and stop scheduling requests if the job
            # was cancelled or another delivery replaced this worker's claim.
            if not await asyncio.to_thread(store.save_batch, vectors, retry_code if pending else None):
                return None
            if any(failure.fatal for failure in failures):
                break
        return failures
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def embed_document(
    store: EmbeddingJobStore,
    open_embedder: Callable[[], AbstractAsyncContextManager[GeminiEmbedder]] = open_gemini_embedder,
) -> str:
    filename = await asyncio.to_thread(store.claim)
    if filename is None:
        return "unclaimed"

    error_code = None
    try:
        async with open_embedder() as embedder:
            cursor = -1
            while batch := await asyncio.to_thread(store.load_batch, cursor, settings.EMBEDDING_BATCH_SIZE, filename):
                cursor = batch[-1].index
                failures = await _embed_batch(store, embedder, batch)
                if failures is None:
                    return "claim_lost"
                if failures:
                    fatal = next((failure for failure in failures if failure.fatal), None)
                    error_code = (fatal or failures[0]).code
                    # Avoid repeatedly calling an unavailable provider across the rest of the document.
                    if fatal or (
                        len(failures) == len(batch)
                        and all(f.code in ("rate_limited", "provider_unavailable") for f in failures)
                    ):
                        break
    except EmbeddingFailure as exc:
        error_code = exc.code
    except Exception as exc:
        logger.error("Embedding pipeline stopped (%s).", type(exc).__name__)
        error_code = "worker_error"

    return await asyncio.to_thread(store.finish, error_code) or "claim_lost"
