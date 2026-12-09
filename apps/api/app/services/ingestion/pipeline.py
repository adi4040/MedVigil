import logging
import os
import tempfile
from typing import Any, Callable, Dict, Optional
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.document import DocumentChunk, DocumentContent
from app.services.embeddings.jobs import reset_embedding_job, utcnow
from app.services.ingestion.chunker import DoclingHybridChunker
from app.services.ingestion.metadata import extract_document_context
from app.services.ingestion.parser import DoclingPdfParser
from app.services.ingestion.state import PROCESSING_LEASE, ingestion_lease_expired
from app.services.storage.document_files import download_stored_pdf
from app.services.storage.supabase_s3 import SupabaseS3StorageClient

logger = logging.getLogger(__name__)


def _lock_content(session: Session, content_id: str) -> DocumentContent | None:
    return session.scalar(
        select(DocumentContent)
        .where(DocumentContent.id == content_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _summary(content: DocumentContent, embedding_job_id: str | None = None) -> Dict[str, Any]:
    return {
        "content_id": content.id,
        "ingestion_status": content.ingestion_status,
        "page_count": content.page_count,
        "chunk_count": content.chunk_count,
        "embedding_job_id": embedding_job_id,
    }


def _emit_progress(
    on_progress: Optional[Callable[[str, int], None]],
    stage: str,
    progress_pct: int,
) -> None:
    if on_progress is None:
        return
    try:
        on_progress(stage, progress_pct)
    except Exception as exc:
        logger.debug("Progress callback failed for %s (%s%%): %s", stage, progress_pct, exc)


def ingest_content_sync(
    content_id: str,
    session: Session,
    storage: SupabaseS3StorageClient,
    parser: Optional[DoclingPdfParser] = None,
    chunker: Optional[DoclingHybridChunker] = None,
    on_progress: Optional[Callable[[str, int], None]] = None,
    task_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse the shared PDF once and persist chunks against its content record."""
    content = _lock_content(session, content_id)
    if content is None or (task_id is not None and content.celery_task_id != task_id):
        session.rollback()
        return {"content_id": content_id, "skipped": True}

    if content.ingestion_status == "ready":
        job_id = content.embedding_job_id if content.embedding_status == "queued" else None
        result = _summary(content, job_id)
        session.commit()
        _emit_progress(on_progress, "ready", 100)
        return result
    if content.ingestion_status == "processing" and not ingestion_lease_expired(content):
        session.rollback()
        return {"content_id": content_id, "skipped": True}

    claim_id = str(uuid4())
    content.ingestion_status = "processing"
    content.ingestion_claim_id = claim_id
    content.ingestion_lease_until = utcnow() + PROCESSING_LEASE
    content.error_message = None
    session.commit()

    active_parser = parser or DoclingPdfParser()
    active_chunker = chunker or DoclingHybridChunker()
    temp_path: Optional[str] = None

    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            temp_path = tmp.name

        _emit_progress(on_progress, "downloading", 25)
        download_stored_pdf(storage, content, temp_path)

        _emit_progress(on_progress, "parsing", 50)
        dl_doc, page_count = active_parser.parse(temp_path)
        doc_context = extract_document_context(dl_doc)

        _emit_progress(on_progress, "chunking", 80)
        if isinstance(active_chunker, DoclingHybridChunker):
            parsed_chunks = active_chunker.chunk(dl_doc, doc_context=doc_context)
        else:
            parsed_chunks = active_chunker.chunk(dl_doc)

        _emit_progress(on_progress, "storing", 92)
        content = _lock_content(session, content_id)
        if content is None or content.ingestion_claim_id != claim_id:
            session.rollback()
            return {"content_id": content_id, "skipped": True}

        session.execute(delete(DocumentChunk).where(DocumentChunk.content_id == content_id))
        chunk_rows = [
            DocumentChunk(
                content_id=content_id,
                chunk_index=c.chunk_index,
                page_number=c.page_number,
                section_heading=c.section_heading,
                content=c.content,
                token_count=c.token_count,
                metadata_json=c.metadata_json,
            )
            for c in parsed_chunks
        ]
        session.add_all(chunk_rows)

        content.ingestion_status = "ready"
        content.ingestion_claim_id = None
        content.ingestion_lease_until = None
        content.page_count = page_count
        content.chunk_count = len(chunk_rows)
        content.error_message = None
        content.processed_at = utcnow()
        embedding_job_id = (
            reset_embedding_job(content, "queued")
            if chunk_rows else reset_embedding_job(content, "skipped", "no_chunks")
        )
        result = _summary(content, embedding_job_id)
        session.commit()
        _emit_progress(on_progress, "ready", 100)

        logger.info(
            "Ingested document %s: %s pages, %d hybrid chunks stored.",
            content_id,
            page_count,
            len(chunk_rows),
        )
        return result
    except Exception as exc:
        session.rollback()
        failed_content = _lock_content(session, content_id)
        if failed_content is not None and failed_content.ingestion_claim_id == claim_id:
            failed_content.ingestion_status = "failed"
            failed_content.ingestion_claim_id = None
            failed_content.ingestion_lease_until = None
            failed_content.error_message = "Document parsing failed during background ingestion."
        session.commit()
        logger.error("Failed to ingest content %s (%s).", content_id, type(exc).__name__)
        raise
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
