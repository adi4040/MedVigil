from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import func, or_, select, update

from app.models.document import DocumentChunk, UploadedDocument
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


def lease_expired(doc: UploadedDocument) -> bool:
    deadline = doc.embedding_lease_until
    # SQLite returns naive timestamps in tests; job timestamps are always stored in UTC.
    return deadline is None or deadline.replace(tzinfo=deadline.tzinfo or timezone.utc) <= utcnow()


def expired_lease_clause(now: datetime):
    return or_(UploadedDocument.embedding_lease_until.is_(None), UploadedDocument.embedding_lease_until <= now)


def reset_embedding_job(doc: UploadedDocument, status: str, error_code: str | None = None) -> str | None:
    """Set a fresh state and fence all deliveries from the previous job."""
    doc.embedding_status = status
    doc.embedding_error_code = error_code
    doc.embedding_job_id = str(uuid4()) if status == "queued" else None
    doc.embedding_claim_id = None
    doc.embedding_lease_until = None
    doc.embedding_updated_at = utcnow()
    return doc.embedding_job_id


def missing_chunks(document_id):
    return select(DocumentChunk.id).where(
        DocumentChunk.document_id == document_id,
        DocumentChunk.embedding.is_(None),
    ).exists()


def chunk_counts(document_ids: list[str]):
    return (
        select(
            DocumentChunk.document_id,
            func.count().label("total"),
            func.count().filter(DocumentChunk.embedding.is_not(None)).label("embedded"),
        )
        .where(DocumentChunk.document_id.in_(document_ids))
        .group_by(DocumentChunk.document_id)
    )


def embedding_progress(doc: UploadedDocument, total: int, embedded: int) -> DocumentEmbeddingProgress:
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


def record_dispatch_failure(document_id: str, job_id: str):
    return (
        update(UploadedDocument)
        .where(
            UploadedDocument.id == document_id,
            UploadedDocument.embedding_job_id == job_id,
            UploadedDocument.embedding_status == "queued",
        )
        .values(embedding_status="failed", embedding_error_code="queue_unavailable", embedding_updated_at=utcnow())
    )
