from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import func, or_, select, update

from app.models.document import DocumentChunk, DocumentContent
from app.schemas.documents import DocumentEmbeddingProgress


RUNNING_STATES = ("processing", "retrying")
ERROR_MESSAGES = {
    "no_chunks": "No text chunks were extracted from this document.",
    "queue_unavailable": "Could not queue embeddings. Select Continue to try again.",
    "worker_interrupted": "The embedding worker stopped responding. Select Continue to resume.",
    "missing_key": "The embedding worker is missing its Gemini API key.",
    "provider_auth": "Gemini rejected the embedding worker's credentials or permissions.",
    "rate_limited": "The Gemini embedding quota was reached.",
    "provider_unavailable": "Gemini could not be reached or did not respond in time.",
    "provider_rejected": "Gemini rejected an embedding request.",
    "invalid_vector": "Gemini returned an invalid embedding vector.",
    "worker_error": "The embedding worker encountered an error. Select Continue to resume.",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def lease_expired(doc: DocumentContent) -> bool:
    deadline = doc.embedding_lease_until
    # SQLite returns naive timestamps in tests; job timestamps are always stored in UTC.
    return deadline is None or deadline.replace(tzinfo=deadline.tzinfo or timezone.utc) <= utcnow()


def expired_lease_clause(now: datetime):
    return or_(DocumentContent.embedding_lease_until.is_(None), DocumentContent.embedding_lease_until <= now)


def reset_embedding_job(doc: DocumentContent, status: str, error_code: str | None = None) -> str | None:
    """Set a fresh state and fence all deliveries from the previous job."""
    doc.embedding_status = status
    doc.embedding_error_code = error_code
    doc.embedding_job_id = str(uuid4()) if status == "queued" else None
    doc.embedding_claim_id = None
    doc.embedding_lease_until = None
    doc.embedding_updated_at = utcnow()
    return doc.embedding_job_id


def missing_chunks(content_id):
    return select(DocumentChunk.id).where(
        DocumentChunk.content_id == content_id,
        DocumentChunk.embedding.is_(None),
    ).exists()


def chunk_counts(content_ids: list[str]):
    return (
        select(
            DocumentChunk.content_id,
            func.count().label("total"),
            func.count().filter(DocumentChunk.embedding.is_not(None)).label("embedded"),
        )
        .where(DocumentChunk.content_id.in_(content_ids))
        .group_by(DocumentChunk.content_id)
    )


def embedding_progress(doc: DocumentContent, total: int, embedded: int) -> DocumentEmbeddingProgress:
    state = doc.embedding_status
    error = doc.embedding_error_code
    parsed = doc.ingestion_status == "ready"
    if parsed and total == 0:
        state, error = "skipped", "no_chunks"
    elif parsed and embedded == total:
        state, error = "ready", None
    elif state in RUNNING_STATES and lease_expired(doc):
        state, error = "interrupted", "worker_interrupted"

    return DocumentEmbeddingProgress(
        status=state,
        embedded_chunks=embedded,
        total_chunks=total,
        progress_pct=(100 * embedded // total) if total else 0,
        error_code=error,
        error_message=ERROR_MESSAGES.get(error) if error else None,
        can_continue=parsed and state in ("pending", "queued", "interrupted", "failed", "cancelled"),
        can_cancel=parsed and state in ("pending", "queued", "processing", "retrying", "interrupted", "failed"),
    )


def record_dispatch_failure(content_id: str, job_id: str):
    return (
        update(DocumentContent)
        .where(
            DocumentContent.id == content_id,
            DocumentContent.embedding_job_id == job_id,
            DocumentContent.embedding_status == "queued",
        )
        .values(embedding_status="failed", embedding_error_code="queue_unavailable", embedding_updated_at=utcnow())
    )
