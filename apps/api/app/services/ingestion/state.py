from datetime import timedelta, timezone
from uuid import uuid4

from sqlalchemy import update

from app.models.document import DocumentContent
from app.services.embeddings.jobs import utcnow


QUEUE_LEASE = timedelta(minutes=10)
PROCESSING_LEASE = timedelta(minutes=30)


def ingestion_lease_expired(content: DocumentContent) -> bool:
    deadline = content.ingestion_lease_until
    return deadline is None or deadline.replace(tzinfo=deadline.tzinfo or timezone.utc) <= utcnow()


def reserve_ingestion(content: DocumentContent, *, retry_failed: bool = False) -> str | None:
    """Reserve a single task while holding the content row lock."""
    status = content.ingestion_status
    if (
        status == "ready"
        or (status == "failed" and not retry_failed)
        or (status in ("queued", "processing") and not ingestion_lease_expired(content))
    ):
        return None
    task_id = str(uuid4())
    content.ingestion_status = "queued"
    content.celery_task_id = task_id
    content.ingestion_claim_id = None
    content.ingestion_lease_until = utcnow() + QUEUE_LEASE
    content.error_message = None
    return task_id


def release_unpublished_ingestion(content_id: str, task_id: str):
    return (
        update(DocumentContent)
        .where(
            DocumentContent.id == content_id,
            DocumentContent.celery_task_id == task_id,
            DocumentContent.ingestion_status == "queued",
        )
        .values(ingestion_status="pending", celery_task_id=None, ingestion_lease_until=None)
    )
