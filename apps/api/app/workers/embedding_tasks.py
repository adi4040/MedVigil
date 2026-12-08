import asyncio
import logging

from sqlalchemy.orm import sessionmaker

from app.db.session import get_sync_session_factory
from app.services.embeddings.jobs import record_dispatch_failure
from app.services.embeddings.pipeline import embed_document
from app.services.embeddings.store import EmbeddingJobStore
from app.workers.celery_app import celery_app


logger = logging.getLogger(__name__)


@celery_app.task(name="app.workers.embedding_tasks.generate_document_embeddings", ignore_result=True)
def generate_document_embeddings(document_id: str, job_id: str) -> None:
    try:
        store = EmbeddingJobStore(get_sync_session_factory(), document_id, job_id)
        result = asyncio.run(embed_document(store))
    except Exception as exc:
        # If the DB is unavailable, the existing lease will expire and the job is resumable.
        logger.error("Embedding worker stopped for document %s (%s).", document_id, type(exc).__name__)
        return
    logger.info("Embedding job for document %s finished with status %s.", document_id, result)


def publish_embedding_job(document_id: str, job_id: str) -> bool:
    """Publish only identifiers. All job state and progress live in PostgreSQL."""
    try:
        generate_document_embeddings.apply_async(
            args=(document_id, job_id),
            retry=True,
            retry_policy={"max_retries": 2, "interval_start": 0, "interval_step": 0.5, "interval_max": 1},
        )
    except Exception as exc:
        logger.warning("Could not queue embeddings for document %s (%s).", document_id, type(exc).__name__)
        return False
    return True


def dispatch_embedding_job(session_factory: sessionmaker, document_id: str, job_id: str) -> bool:
    if publish_embedding_job(document_id, job_id):
        return True
    try:
        with session_factory.begin() as session:
            session.execute(record_dispatch_failure(document_id, job_id))
    except Exception as exc:
        logger.warning("Could not record embedding queue error for %s (%s).", document_id, type(exc).__name__)
    return False
