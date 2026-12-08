import logging
from typing import Any, Dict

from sqlalchemy.exc import OperationalError

from app.db.session import get_sync_session_factory
from app.models.document import UploadedDocument
from app.services.ingestion.pipeline import ingest_document_sync
from app.services.storage import StorageConfigurationError, get_supabase_s3_client
from app.workers.celery_app import celery_app
from app.workers.embedding_tasks import dispatch_embedding_job

logger = logging.getLogger(__name__)


def _set_document_status_safe(
    session_factory: Any,
    document_id: str,
    status_value: str,
    error_message: str | None = None,
) -> None:
    """Best-effort DB status update on worker setup errors, retries, or exhaustion."""
    try:
        with session_factory() as session:
            doc = session.get(UploadedDocument, document_id)
            if doc is not None and doc.ingestion_status != "ready":
                doc.ingestion_status = status_value
                doc.error_message = error_message
                session.commit()
    except Exception as db_exc:
        logger.error(
            "Failed to persist '%s' status for document %s: %s",
            status_value,
            document_id,
            db_exc,
        )


@celery_app.task(
    bind=True,
    name="app.workers.tasks.ingest_uploaded_pdf",
    max_retries=3,
    default_retry_delay=10,
)
def ingest_uploaded_pdf(self, document_id: str) -> Dict[str, Any]:
    """Celery task: download PDF from Supabase S3, parse with Docling, and store chunks."""
    session_factory = get_sync_session_factory()

    try:
        storage = get_supabase_s3_client()
    except StorageConfigurationError as exc:
        logger.error("Worker storage configuration error for %s: %s", document_id, exc)
        _set_document_status_safe(
            session_factory,
            document_id,
            "failed",
            "Worker storage configuration error.",
        )
        raise
    except Exception as exc:
        logger.error("Unexpected worker setup error for %s: %s", document_id, exc, exc_info=True)
        _set_document_status_safe(
            session_factory,
            document_id,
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
            logger.debug("Unable to publish Celery progress for %s: %s", document_id, state_exc)

    try:
        with session_factory() as session:
            result = ingest_document_sync(
                document_id=document_id,
                session=session,
                storage=storage,
                on_progress=_on_progress,
            )
    except ValueError:
        # Missing document record cannot be retried
        raise
    except OperationalError as exc:
        if self.request.retries < self.max_retries:
            countdown = min(60, 10 * (2 ** self.request.retries))
            logger.warning(
                "Transient DB error while ingesting document %s (attempt %d): %s",
                document_id,
                self.request.retries + 1,
                exc,
            )
            _set_document_status_safe(session_factory, document_id, "queued", None)
            raise self.retry(exc=exc, countdown=countdown)
        _set_document_status_safe(
            session_factory,
            document_id,
            "failed",
            "Database remained unavailable after background retries.",
        )
        raise

    except Exception as exc:
        if self.request.retries < self.max_retries:
            countdown = min(60, 10 * (2 ** self.request.retries))
            logger.warning(
                "Retrying document ingestion for %s in %ds after error: %s",
                document_id,
                countdown,
                exc,
            )
            _set_document_status_safe(session_factory, document_id, "queued", None)
            raise self.retry(exc=exc, countdown=countdown)
        _set_document_status_safe(
            session_factory,
            document_id,
            "failed",
            "Document parsing failed after maximum background retries.",
        )
        raise

    # Dispatch after the chunk commit, without sending embedding errors through Docling retries.
    if job_id := result.pop("embedding_job_id", None):
        dispatch_embedding_job(session_factory, document_id, job_id)
    return result
