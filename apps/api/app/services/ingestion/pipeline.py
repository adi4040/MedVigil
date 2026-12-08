from datetime import datetime, timezone
import logging
import os
import tempfile
from typing import Any, Callable, Dict, Optional

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.document import DocumentChunk, UploadedDocument
from app.services.embeddings.jobs import reset_embedding_job
from app.services.ingestion.chunker import DoclingHybridChunker
from app.services.ingestion.metadata import extract_document_context
from app.services.ingestion.parser import DoclingPdfParser
from app.services.storage.supabase_s3 import SupabaseS3StorageClient

logger = logging.getLogger(__name__)


def _clone_existing_chunks(
    session: Session,
    target_doc: UploadedDocument,
    source_doc: UploadedDocument,
) -> int:
    """Reuse existing parsed chunks when an identical SHA-256 PDF was already processed."""
    source_chunks = (
        session.execute(
            select(DocumentChunk)
            .where(DocumentChunk.document_id == source_doc.id)
            .order_by(DocumentChunk.chunk_index)
        )
        .scalars()
        .all()
    )
    session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == target_doc.id))
    cloned = [
        DocumentChunk(
            document_id=target_doc.id,
            patient_id=target_doc.patient_id,
            chunk_index=c.chunk_index,
            page_number=c.page_number,
            section_heading=c.section_heading,
            content=c.content,
            token_count=c.token_count,
            metadata_json=c.metadata_json,
        )
        for c in source_chunks
    ]
    session.add_all(cloned)
    return len(cloned)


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


def ingest_document_sync(
    document_id: str,
    session: Session,
    storage: SupabaseS3StorageClient,
    parser: Optional[DoclingPdfParser] = None,
    chunker: Optional[DoclingHybridChunker] = None,
    on_progress: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """Download a PDF from Supabase S3, parse with Docling, hybrid-chunk, and store in PostgreSQL."""
    doc = session.get(UploadedDocument, document_id)
    if doc is None:
        raise ValueError(f"UploadedDocument '{document_id}' not found.")

    if doc.ingestion_status == "ready":
        logger.info("Document %s already ingested; skipping.", document_id)
        _emit_progress(on_progress, "ready", 100)
        return {
            "document_id": doc.id,
            "ingestion_status": doc.ingestion_status,
            "page_count": doc.page_count,
            "chunk_count": doc.chunk_count,
            "deduplicated": True,
            "embedding_job_id": doc.embedding_job_id if doc.embedding_status == "queued" else None,
        }

    # Check for SHA-256 deduplication against previously completed documents
    existing_ready = (
        session.execute(
            select(UploadedDocument)
            .where(
                UploadedDocument.sha256 == doc.sha256,
                UploadedDocument.ingestion_status == "ready",
                UploadedDocument.id != doc.id,
            )
            .limit(1)
        )
        .scalars()
        .first()
    )
    if existing_ready is not None:
        cloned_count = _clone_existing_chunks(session, doc, existing_ready)
        if cloned_count > 0:
            doc.ingestion_status = "ready"
            doc.page_count = existing_ready.page_count
            doc.chunk_count = cloned_count
            doc.error_message = None
            doc.processed_at = datetime.now(timezone.utc)
            embedding_job_id = reset_embedding_job(doc, "queued")
            session.commit()
            logger.info(
                "Deduplicated document %s from %s (%d chunks).",
                doc.id,
                existing_ready.id,
                cloned_count,
            )
            _emit_progress(on_progress, "ready", 100)
            return {
                "document_id": doc.id,
                "ingestion_status": doc.ingestion_status,
                "page_count": doc.page_count,
                "chunk_count": doc.chunk_count,
                "deduplicated": True,
                "embedding_job_id": embedding_job_id,
            }

    doc.ingestion_status = "processing"
    doc.error_message = None
    session.commit()

    active_parser = parser or DoclingPdfParser()
    active_chunker = chunker or DoclingHybridChunker()
    temp_path: Optional[str] = None

    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            temp_path = tmp.name

        _emit_progress(on_progress, "downloading", 25)
        storage.download_to_file_sync(doc.object_key, temp_path)

        _emit_progress(on_progress, "parsing", 50)
        dl_doc, page_count = active_parser.parse(temp_path)
        doc_context = extract_document_context(
            dl_doc=dl_doc,
            filename=doc.original_filename,
            object_key=doc.object_key,
        )

        _emit_progress(on_progress, "chunking", 80)
        if isinstance(active_chunker, DoclingHybridChunker):
            parsed_chunks = active_chunker.chunk(dl_doc, doc_context=doc_context)
        else:
            parsed_chunks = active_chunker.chunk(dl_doc)

        _emit_progress(on_progress, "storing", 92)
        session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == doc.id))
        chunk_rows = [
            DocumentChunk(
                document_id=doc.id,
                patient_id=doc.patient_id,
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

        doc.ingestion_status = "ready"
        doc.page_count = page_count
        doc.chunk_count = len(chunk_rows)
        doc.error_message = None
        doc.processed_at = datetime.now(timezone.utc)
        embedding_job_id = (
            reset_embedding_job(doc, "queued") if chunk_rows else reset_embedding_job(doc, "skipped", "no_chunks")
        )
        session.commit()
        _emit_progress(on_progress, "ready", 100)

        logger.info(
            "Ingested document %s: %s pages, %d hybrid chunks stored.",
            doc.id,
            page_count,
            len(chunk_rows),
        )
        return {
            "document_id": doc.id,
            "ingestion_status": doc.ingestion_status,
            "page_count": doc.page_count,
            "chunk_count": doc.chunk_count,
            "deduplicated": False,
            "embedding_job_id": embedding_job_id,
        }
    except Exception as exc:
        session.rollback()
        failed_doc = session.get(UploadedDocument, document_id)
        if failed_doc is not None:
            failed_doc.ingestion_status = "failed"
            failed_doc.error_message = "Document parsing failed during background ingestion."
            session.commit()
        logger.error("Failed to ingest document %s: %s", document_id, exc, exc_info=True)
        raise
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
