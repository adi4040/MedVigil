import asyncio
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.document_embeddings import read_embedding_progress, router as embeddings_router
from app.core.config import settings
from app.db.session import get_db
from app.models.document import DocumentChunk, UploadedDocument
from app.schemas.documents import (
    DocumentChunkOut,
    DocumentStatusResponse,
    PdfUploadResponse,
    PresignedUrlResponse,
)
from app.services.storage import (
    PdfValidationError,
    StorageConfigurationError,
    SupabaseS3StorageClient,
    get_supabase_s3_client,
)
from app.workers.celery_app import celery_app
from app.workers.tasks import ingest_uploaded_pdf

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/documents", tags=["Documents"])
router.include_router(embeddings_router)


def _get_storage_client_or_503() -> SupabaseS3StorageClient:
    try:
        return get_supabase_s3_client()
    except StorageConfigurationError as exc:
        logger.error("Supabase S3 storage is not configured: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Document storage service is not configured.",
        )


def _enqueue_ingestion_task(document_id: str) -> str:
    """Publish PDF ingestion task to Redis via Celery and return task ID."""
    async_result = ingest_uploaded_pdf.delay(document_id)
    return str(async_result.id)


_DEFAULT_STAGE_PROGRESS = {
    "pending": ("pending", 5),
    "queued": ("queued", 10),
    "processing": ("parsing", 45),
    "ready": ("ready", 100),
    "failed": ("failed", 0),
}


def _read_celery_progress(task_id: str) -> Optional[tuple[str, int]]:
    """Read Celery PROGRESS metadata from Redis result backend if available."""
    try:
        result = celery_app.AsyncResult(task_id)
        if result.state == "PROGRESS" and isinstance(result.info, dict):
            stage = result.info.get("stage")
            pct = result.info.get("progress_pct")
            if isinstance(stage, str) and isinstance(pct, int):
                return stage, max(0, min(100, pct))
    except Exception:
        return None
    return None


@router.post(
    "/upload",
    response_model=PdfUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload Clinical PDF to Supabase S3 & Queue Docling Ingestion",
    description=(
        "Validates a PDF file, uploads it to Supabase S3 storage, persists metadata in "
        "Supabase PostgreSQL, and publishes a Celery task to Redis for Docling hybrid chunking."
    ),
)
async def upload_pdf_document(
    file: UploadFile = File(...),
    patient_id: Optional[str] = Form(default=None),
    db: AsyncSession = Depends(get_db),
    storage: SupabaseS3StorageClient = Depends(_get_storage_client_or_503),
) -> PdfUploadResponse:
    """Upload a PDF document to Supabase S3, persist metadata, and queue Celery parsing."""
    max_bytes = settings.PDF_MAX_UPLOAD_BYTES
    raw_bytes = await file.read(max_bytes + 1)
    clean_patient_id = patient_id.strip() if patient_id and patient_id.strip() else None

    try:
        uploaded = await storage.upload_pdf(
            data=raw_bytes,
            filename=file.filename,
            content_type=file.content_type,
            patient_id=clean_patient_id,
            max_bytes=max_bytes,
        )
    except PdfValidationError as exc:
        raise HTTPException(
            status_code=(
                status.HTTP_413_CONTENT_TOO_LARGE
                if exc.is_too_large
                else status.HTTP_400_BAD_REQUEST
            ),
            detail=str(exc),
        )
    except Exception as exc:
        logger.error("Supabase S3 PDF upload failed: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to store PDF document in object storage.",
        )

    doc = UploadedDocument(
        patient_id=clean_patient_id,
        original_filename=uploaded["original_filename"],
        content_type=uploaded["content_type"],
        size_bytes=uploaded["size_bytes"],
        sha256=uploaded["sha256"],
        storage_bucket=uploaded["bucket"],
        object_key=uploaded["object_key"],
        ingestion_status="pending",
    )
    db.add(doc)
    await db.commit()
    await db.refresh(doc)

    # Publish Celery task to Redis after DB commit so the worker can read the committed row.
    # Update ingestion_status conditionally so we never overwrite processing/ready/failed written by a fast worker.
    try:
        task_id = await asyncio.to_thread(_enqueue_ingestion_task, doc.id)
        await db.execute(
            update(UploadedDocument)
            .where(
                UploadedDocument.id == doc.id,
                UploadedDocument.ingestion_status == "pending",
            )
            .values(ingestion_status="queued", celery_task_id=task_id)
        )
        await db.execute(
            update(UploadedDocument)
            .where(
                UploadedDocument.id == doc.id,
                UploadedDocument.celery_task_id.is_(None),
            )
            .values(celery_task_id=task_id)
        )
        await db.commit()
        db.expire(doc)
        await db.refresh(doc)
    except Exception as exc:
        logger.warning(
            "Uploaded document %s to S3/DB, but failed to publish Celery task to Redis: %s",
            doc.id,
            exc,
        )

    return PdfUploadResponse(
        document_id=doc.id,
        patient_id=doc.patient_id,
        filename=doc.original_filename,
        content_type=doc.content_type,
        size_bytes=doc.size_bytes,
        sha256=doc.sha256,
        bucket=doc.storage_bucket,
        object_key=doc.object_key,
        celery_task_id=doc.celery_task_id,
        ingestion_status=doc.ingestion_status,
        uploaded_at=doc.created_at,
    )


@router.get(
    "/{document_id}",
    response_model=DocumentStatusResponse,
    summary="Get Document Ingestion Status & Chunks",
    description="Returns Docling parsing status, chunk count, and optionally the stored hybrid chunks.",
)
async def get_document_status(
    document_id: str,
    include_chunks: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
) -> DocumentStatusResponse:
    """Return ingestion progress and stored Docling hybrid chunks for a document."""
    doc = await db.get(UploadedDocument, document_id)
    if doc is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )

    chunk_items: Optional[List[DocumentChunkOut]] = None
    if include_chunks:
        rows = (
            await db.execute(
                select(DocumentChunk)
                .where(DocumentChunk.document_id == doc.id)
                .order_by(DocumentChunk.chunk_index)
            )
        ).scalars().all()
        chunk_items = [
            DocumentChunkOut(
                id=c.id,
                chunk_index=c.chunk_index,
                page_number=c.page_number,
                section_heading=c.section_heading,
                content=c.content,
                token_count=c.token_count,
                metadata_json=c.metadata_json,
            )
            for c in rows
        ]

    ingestion_stage, progress_pct = _DEFAULT_STAGE_PROGRESS.get(
        doc.ingestion_status,
        (doc.ingestion_status, 0),
    )
    if doc.ingestion_status == "processing" and doc.celery_task_id:
        celery_progress = await asyncio.to_thread(_read_celery_progress, doc.celery_task_id)
        if celery_progress is not None:
            ingestion_stage, progress_pct = celery_progress

    return DocumentStatusResponse(
        document_id=doc.id,
        patient_id=doc.patient_id,
        filename=doc.original_filename,
        size_bytes=doc.size_bytes,
        sha256=doc.sha256,
        bucket=doc.storage_bucket,
        object_key=doc.object_key,
        celery_task_id=doc.celery_task_id,
        ingestion_status=doc.ingestion_status,
        ingestion_stage=ingestion_stage,
        progress_pct=progress_pct,
        page_count=doc.page_count,
        chunk_count=doc.chunk_count,
        error_message=doc.error_message,
        uploaded_at=doc.created_at,
        processed_at=doc.processed_at,
        embedding=await read_embedding_progress(db, doc),
        chunks=chunk_items,
    )


@router.get(
    "/{document_id}/download-url",
    response_model=PresignedUrlResponse,
    summary="Generate Presigned PDF Download URL",
    description="Generates a short-lived presigned URL to download an uploaded PDF from Supabase S3.",
)
async def get_pdf_download_url(
    document_id: str,
    expires_in: int = Query(default=300, ge=30, le=3600),
    db: AsyncSession = Depends(get_db),
    storage: SupabaseS3StorageClient = Depends(_get_storage_client_or_503),
) -> PresignedUrlResponse:
    """Create a short-lived presigned URL for an uploaded PDF document."""
    result = await db.execute(
        select(UploadedDocument).where(UploadedDocument.id == document_id)
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )

    try:
        url = await storage.create_presigned_download_url(
            object_key=doc.object_key,
            expires_in=expires_in,
        )
    except Exception as exc:
        logger.error("Failed to generate presigned URL for %s: %s", document_id, exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate document download URL.",
        )

    return PresignedUrlResponse(
        document_id=doc.id,
        object_key=doc.object_key,
        url=url,
        expires_in_seconds=expires_in,
    )
