import logging
from typing import Any, Dict

from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from app.db.session import get_sync_session_factory
from app.models.document import DocumentContent
from app.services.embeddings.jobs import utcnow
from app.services.ingestion.pipeline import ingest_content_sync
from app.services.ingestion.state import QUEUE_LEASE
from app.services.storage import StorageConfigurationError, get_supabase_s3_client
from app.workers.celery_app import celery_app
from app.workers.embedding_tasks import dispatch_embedding_job

logger = logging.getLogger(__name__)


def _set_content_status_safe(
    session_factory: Any,
    content_id: str,
    task_id: str,
    status_value: str,
    error_message: str | None = None,
) -> None:
    """Best-effort DB status update on worker setup errors, retries, or exhaustion."""
    try:
        with session_factory() as session:
            session.execute(
                update(DocumentContent)
                .where(
                    DocumentContent.id == content_id,
                    DocumentContent.celery_task_id == task_id,
                    DocumentContent.ingestion_status.not_in(("ready", "processing")),
                )
                .values(
                    ingestion_status=status_value,
                    error_message=error_message,
                    ingestion_claim_id=None,
                    ingestion_lease_until=utcnow() + QUEUE_LEASE if status_value == "queued" else None,
                )
            )
            session.commit()
    except Exception as db_exc:
        logger.error(
            "Failed to persist '%s' status for document %s: %s",
            status_value,
            content_id,
            db_exc,
        )


@celery_app.task(
    bind=True,
    name="app.workers.tasks.ingest_uploaded_pdf",
    max_retries=3,
    default_retry_delay=10,
)
def ingest_document_content(self, content_id: str) -> Dict[str, Any]:
    """Celery task: download PDF from Supabase S3, parse with Docling, and store chunks."""
    session_factory = get_sync_session_factory()
    task_id = self.request.id

    try:
        storage = get_supabase_s3_client()
    except StorageConfigurationError as exc:
        logger.error("Worker storage configuration error for %s: %s", content_id, exc)
        _set_content_status_safe(
            session_factory,
            content_id,
            task_id,
            "failed",
            "Worker storage configuration error.",
        )
        raise
    except Exception as exc:
        logger.error("Unexpected worker setup error for %s (%s).", content_id, type(exc).__name__)
        _set_content_status_safe(
            session_factory,
            content_id,
            task_id,
            "failed",
            "Worker failed to initialize storage client.",
        )
        raise

    def _on_progress(stage: str, progress_pct: int) -> None:
        if not self.request.id:
            return
        try:
            self.update_state(
                state="PROGRESS",
                meta={"stage": stage, "progress_pct": progress_pct},
            )
        except Exception as state_exc:
            logger.debug("Unable to publish Celery progress for %s: %s", content_id, state_exc)

    try:
        with session_factory() as session:
            result = ingest_content_sync(
                content_id=content_id,
                session=session,
                storage=storage,
                on_progress=_on_progress,
                task_id=task_id,
            )
    except OperationalError as exc:
        if self.request.retries < self.max_retries:
            countdown = min(60, 10 * (2 ** self.request.retries))
            logger.warning(
                "Transient DB error while ingesting document %s (attempt %d): %s",
                content_id,
                self.request.retries + 1,
                exc,
            )
            _set_content_status_safe(session_factory, content_id, task_id, "queued")
            raise self.retry(exc=exc, countdown=countdown)
        _set_content_status_safe(
            session_factory,
            content_id,
            task_id,
            "failed",
            "Database remained unavailable after background retries.",
        )
        raise

    except Exception as exc:
        if self.request.retries < self.max_retries:
            countdown = min(60, 10 * (2 ** self.request.retries))
            logger.warning(
                "Retrying document ingestion for %s in %ds after error: %s",
                content_id,
                countdown,
                exc,
            )
            _set_content_status_safe(session_factory, content_id, task_id, "queued")
            raise self.retry(exc=exc, countdown=countdown)
        _set_content_status_safe(
            session_factory,
            content_id,
            task_id,
            "failed",
            "Document parsing failed after maximum background retries.",
        )
        raise

    # Dispatch after the chunk commit, without sending embedding errors through Docling retries.
    if job_id := result.pop("embedding_job_id", None):
        dispatch_embedding_job(session_factory, content_id, job_id)
    return result


def publish_ingestion_job(content_id: str, task_id: str) -> None:
    ingest_document_content.apply_async(
        args=(content_id,), task_id=task_id, retry=True,
        retry_policy={"max_retries": 2, "interval_start": 0, "interval_step": 0.5, "interval_max": 1},
    )
