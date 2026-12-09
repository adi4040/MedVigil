import asyncio
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.document_embeddings import read_embedding_progress, router as embeddings_router
from app.core.config import settings
from app.db.session import get_db
from app.models.document import DocumentChunk, DocumentContent, UploadedDocument
from app.schemas.documents import (
    DocumentChunkOut,
    DocumentDownloadResponse,
    DocumentStatusResponse,
    PdfUploadResponse,
)
from app.services.ingestion.state import release_unpublished_ingestion, reserve_ingestion
from app.services.storage import (
    PdfValidationError,
    StorageConfigurationError,
    SupabaseS3StorageClient,
    get_supabase_s3_client,
)
from app.services.storage.document_files import read_stored_pdf, register_upload
from app.services.storage.supabase_s3 import StoredPdfMissing, sanitize_pdf_filename, validate_pdf_bytes
from app.workers.celery_app import celery_app
from app.workers.tasks import publish_ingestion_job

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


async def _get_upload_with_content(db: AsyncSession, document_id: str) -> tuple[UploadedDocument, DocumentContent]:
    row = (await db.execute(
        select(UploadedDocument, DocumentContent)
        .join(DocumentContent, DocumentContent.id == UploadedDocument.content_id)
        .where(UploadedDocument.id == document_id)
    )).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
    return row[0], row[1]


def _chunk_for_upload(chunk: DocumentChunk, filename: str) -> DocumentChunkOut:
    metadata = dict(chunk.metadata_json) if isinstance(chunk.metadata_json, dict) else {}
    text = chunk.content
    # Legacy chunks contain a generated Source field in their prefix. Hide it in the
    # response while preserving the stored text and any vectors based on it.
    header, sep, body = text.partition("\n\n")
    if metadata.get("source") and sep and header.startswith("[") and header.endswith("]"):
        fields = [field for field in header[1:-1].split(" | ") if not field.startswith("Source: ")]
        text = f"[{' | '.join(fields)}]{sep}{body}" if fields else body
    metadata["source"] = filename
    return DocumentChunkOut(
        id=chunk.id,
        chunk_index=chunk.chunk_index,
        page_number=chunk.page_number,
        section_heading=chunk.section_heading,
        content=text,
        token_count=chunk.token_count,
        metadata_json=metadata,
    )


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
    summary="Register a clinical PDF upload",
    description=(
        "Registers an upload receipt, reusing stored PDF bytes, chunks, and embeddings by SHA-256."
    ),
)
async def upload_pdf_document(
    file: UploadFile = File(...),
    patient_id: Optional[str] = Form(default=None),
    db: AsyncSession = Depends(get_db),
    storage: SupabaseS3StorageClient = Depends(_get_storage_client_or_503),
) -> PdfUploadResponse:
    max_bytes = settings.PDF_MAX_UPLOAD_BYTES
    raw_bytes = await file.read(max_bytes + 1)
    clean_patient_id = patient_id.strip() if patient_id and patient_id.strip() else None

    try:
        filename = validate_pdf_bytes(raw_bytes, file.filename, file.content_type, max_bytes)
    except PdfValidationError as exc:
        raise HTTPException(
            status_code=(
                status.HTTP_413_CONTENT_TOO_LARGE
                if exc.is_too_large
                else status.HTTP_400_BAD_REQUEST
            ),
            detail=str(exc),
        )
    try:
        doc, content, reused = await register_upload(db, storage, raw_bytes, filename, clean_patient_id)
        task_id = reserve_ingestion(content, retry_failed=True)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.error("PDF registration failed (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to store PDF document in object storage.",
        )

    if task_id:
        try:
            await asyncio.to_thread(publish_ingestion_job, content.id, task_id)
        except Exception as exc:
            logger.warning("Could not queue content %s (%s).", content.id, type(exc).__name__)
            await db.execute(release_unpublished_ingestion(content.id, task_id))
            await db.commit()
        await db.refresh(content)

    return PdfUploadResponse(
        document_id=doc.id,
        patient_id=doc.patient_id,
        filename=doc.original_filename,
        content_type=content.content_type,
        size_bytes=content.size_bytes,
        sha256=content.sha256,
        reused_content=reused,
        celery_task_id=content.celery_task_id,
        ingestion_status=content.ingestion_status,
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
    doc, content = await _get_upload_with_content(db, document_id)

    chunk_items: Optional[List[DocumentChunkOut]] = None
    if include_chunks:
        rows = (
            await db.execute(
                select(DocumentChunk)
                .where(DocumentChunk.content_id == content.id)
                .order_by(DocumentChunk.chunk_index)
            )
        ).scalars().all()
        chunk_items = [_chunk_for_upload(c, doc.original_filename) for c in rows]

    ingestion_stage, progress_pct = _DEFAULT_STAGE_PROGRESS.get(
        content.ingestion_status,
        (content.ingestion_status, 0),
    )
    if content.ingestion_status == "processing" and content.celery_task_id:
        celery_progress = await asyncio.to_thread(_read_celery_progress, content.celery_task_id)
        if celery_progress is not None:
            ingestion_stage, progress_pct = celery_progress

    return DocumentStatusResponse(
        document_id=doc.id,
        patient_id=doc.patient_id,
        filename=doc.original_filename,
        size_bytes=content.size_bytes,
        sha256=content.sha256,
        celery_task_id=content.celery_task_id,
        ingestion_status=content.ingestion_status,
        ingestion_stage=ingestion_stage,
        progress_pct=progress_pct,
        page_count=content.page_count,
        chunk_count=content.chunk_count,
        error_message=content.error_message,
        uploaded_at=doc.created_at,
        processed_at=content.processed_at,
        embedding=await read_embedding_progress(db, content),
        chunks=chunk_items,
    )


@router.get(
    "/{document_id}/download-url",
    response_model=DocumentDownloadResponse,
    summary="Get the upload's PDF download path",
)
async def get_pdf_download_url(
    document_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> DocumentDownloadResponse:
    doc, _ = await _get_upload_with_content(db, document_id)
    return DocumentDownloadResponse(
        document_id=doc.id,
        url=request.url_for("download_document_pdf", document_id=doc.id).path,
    )


@router.get(
    "/{document_id}/download",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}}},
    summary="Download the shared PDF using this upload's filename",
)
async def download_document_pdf(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    storage: SupabaseS3StorageClient = Depends(_get_storage_client_or_503),
) -> Response:
    doc, content = await _get_upload_with_content(db, document_id)
    try:
        pdf = await asyncio.to_thread(read_stored_pdf, storage, content)
    except StoredPdfMissing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stored PDF could not be found.") from None
    except Exception as exc:
        logger.error("Failed to read PDF for upload %s (%s).", document_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to retrieve stored PDF.",
        ) from None

    filename = sanitize_pdf_filename(doc.original_filename)
    return Response(
        content=pdf, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "private, no-store"},
    )
