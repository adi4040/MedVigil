import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import random
from threading import Lock
from time import monotonic

from google import genai
from google.genai import errors, types
from google.genai.client import AsyncClient
import httpx

from app.core.config import settings
from app.models.document import EMBEDDING_DIMENSIONS


EMBEDDING_MODEL = "gemini-embedding-2"
REQUEST_TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3
MAX_RETRY_DELAY_SECONDS = 60


class EmbeddingFailure(Exception):
    def __init__(self, code: str, *, fatal: bool = False):
        super().__init__(code)
        self.code = code
        self.fatal = fatal


class RequestPacer:
    """Space out requests across successive jobs in the same worker process."""

    def __init__(self):
        self._next_request = 0.0
        self._lock = Lock()

    async def wait(self, requests_per_minute: int) -> None:
        interval = 60 / requests_per_minute
        while True:
            with self._lock:
                now = monotonic()
                delay = self._next_request - now
                if delay <= 0:
                    self._next_request = now + interval
                    return
            await asyncio.sleep(delay)


_pacer = RequestPacer()


def _retry_after(exc: errors.APIError) -> float:
    headers = getattr(exc.response, "headers", {})
    value = headers.get("retry-after")
    if value:
        try:
            seconds = float(value)
            return max(0, seconds) if math.isfinite(seconds) else 0
        except ValueError:
            try:
                deadline = parsedate_to_datetime(value)
                deadline = deadline.replace(tzinfo=deadline.tzinfo or timezone.utc)
                return max(0, (deadline - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return 0


class GeminiEmbedder:
    def __init__(self, client: AsyncClient):
        self._client = client
        self._semaphore = asyncio.Semaphore(settings.EMBEDDING_CONCURRENCY)

    async def _embed_contents(
        self,
        contents: str,
        on_retry: Callable[[str], None] | None = None,
    ) -> list[float]:
        for attempt in range(MAX_ATTEMPTS):
            retry_after = 0.0
            try:
                async with self._semaphore:
                    await _pacer.wait(settings.EMBEDDING_REQUESTS_PER_MINUTE)
                    async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                        response = await self._client.models.embed_content(
                            model=EMBEDDING_MODEL,
                            contents=contents,
                            config=types.EmbedContentConfig(output_dimensionality=EMBEDDING_DIMENSIONS),
                        )
            except errors.APIError as exc:
                status = exc.code or 0
                if status == 429:
                    code = "rate_limited"
                elif status == 408 or status >= 500:
                    code = "provider_unavailable"
                elif status in (401, 403):
                    raise EmbeddingFailure("provider_auth", fatal=True) from None
                else:
                    raise EmbeddingFailure("provider_rejected", fatal=status == 404) from None
                retry_after = _retry_after(exc)
            except (httpx.TransportError, TimeoutError):
                code = "provider_unavailable"
            else:
                embeddings = response.embeddings or []
                values = embeddings[0].values if len(embeddings) == 1 else None
                if (
                    values is None
                    or len(values) != EMBEDDING_DIMENSIONS
                    or not all(math.isfinite(value) for value in values)
                ):
                    raise EmbeddingFailure("invalid_vector")
                return values

            if attempt == MAX_ATTEMPTS - 1 or retry_after > MAX_RETRY_DELAY_SECONDS:
                raise EmbeddingFailure(code)
            if on_retry is not None:
                on_retry(code)
            await asyncio.sleep(max(retry_after, (2 ** attempt) + random.random()))

        raise AssertionError("Embedding attempts exhausted without a result")

    async def embed(self, title: str, content: str, on_retry: Callable[[str], None]) -> list[float]:
        text = f"title: {title} | text: {content}"
        return await self._embed_contents(text, on_retry=on_retry)

    async def embed_query(
        self,
        query: str,
        on_retry: Callable[[str], None] | None = None,
    ) -> list[float]:
        """Generate an embedding vector for a user search query using the shared model and dimensions."""
        return await self._embed_contents(query.strip(), on_retry=on_retry)


@asynccontextmanager
async def open_gemini_embedder():
    if not settings.GEMINI_API_KEY:
        raise EmbeddingFailure("missing_key", fatal=True)

    with genai.Client(api_key=settings.GEMINI_API_KEY, vertexai=False) as client:
        async with client.aio as async_client:
            yield GeminiEmbedder(async_client)
