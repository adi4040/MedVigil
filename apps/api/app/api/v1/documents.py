import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import get_db
from app.models.document import UploadedDocument
from app.schemas.documents import PdfUploadResponse, PresignedUrlResponse
from app.services.storage import (
    PdfValidationError,
    StorageConfigurationError,
    SupabaseS3StorageClient,
    get_supabase_s3_client,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/documents", tags=["Documents"])


def _get_storage_client_or_503() -> SupabaseS3StorageClient:
    try:
        return get_supabase_s3_client()
    except StorageConfigurationError as exc:
        logger.error("Supabase S3 storage is not configured: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Document storage service is not configured.",
        )


@router.post(
    "/upload",
    response_model=PdfUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload Clinical PDF to Supabase S3",
    description="Validates a PDF file, uploads it to Supabase S3 storage, and persists metadata.",
)
async def upload_pdf_document(
    file: UploadFile = File(...),
    patient_id: Optional[str] = Form(default=None),
    db: AsyncSession = Depends(get_db),
    storage: SupabaseS3StorageClient = Depends(_get_storage_client_or_503),
) -> PdfUploadResponse:
    """Upload a PDF document to Supabase S3 and store metadata in PostgreSQL."""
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
    )
    db.add(doc)
    await db.flush()
    await db.refresh(doc)

    return PdfUploadResponse(
        document_id=doc.id,
        patient_id=doc.patient_id,
        filename=doc.original_filename,
        content_type=doc.content_type,
        size_bytes=doc.size_bytes,
        sha256=doc.sha256,
        bucket=doc.storage_bucket,
        object_key=doc.object_key,
        uploaded_at=doc.created_at,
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
