from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class PdfUploadResponse(BaseModel):
    """Metadata returned after uploading a PDF to Supabase S3 and queuing parsing."""

    document_id: str = Field(..., description="Unique uploaded document UUID.")
    patient_id: Optional[str] = Field(default=None, description="Optional patient identifier.")
    filename: str = Field(..., description="Sanitized PDF filename.")
    content_type: str = Field(..., description="MIME content type.")
    size_bytes: int = Field(..., description="Uploaded file size in bytes.")
    sha256: str = Field(..., description="SHA-256 hex digest of file contents.")
    bucket: str = Field(..., description="Supabase S3 bucket name.")
    object_key: str = Field(..., description="Object key in Supabase S3.")
    celery_task_id: Optional[str] = Field(
        default=None,
        description="Celery task ID queued in Redis for Docling parsing.",
    )
    ingestion_status: str = Field(
        default="pending",
        description="Document ingestion state: pending, queued, processing, ready, or failed.",
    )
    uploaded_at: datetime = Field(..., description="UTC timestamp when stored.")


class DocumentChunkOut(BaseModel):
    """Stored Docling HybridChunker text chunk."""

    id: str = Field(..., description="Unique chunk UUID.")
    chunk_index: int = Field(..., description="Zero-based chunk sequence index.")
    page_number: Optional[int] = Field(default=None, description="Source PDF page number.")
    section_heading: Optional[str] = Field(default=None, description="Docling section heading.")
    content: str = Field(..., description="Contextualized chunk text.")
    token_count: int = Field(..., description="Token count of chunk content.")
    metadata_json: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Docling provenance metadata.",
    )


class DocumentEmbeddingProgress(BaseModel):
    status: Literal[
        "pending", "queued", "processing", "retrying", "interrupted", "ready", "failed",
        "skipped", "cancelled",
    ]
    embedded_chunks: int = Field(ge=0)
    total_chunks: int = Field(ge=0)
    progress_pct: int = Field(ge=0, le=100)
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    can_continue: bool
    can_cancel: bool


class DocumentEmbeddingJob(BaseModel):
    document_id: str
    filename: str
    embedding: DocumentEmbeddingProgress


class DocumentEmbeddingJobsResponse(BaseModel):
    items: List[DocumentEmbeddingJob]
    has_more: bool


class DocumentStatusResponse(BaseModel):
    """Current ingestion status and chunk summary for an uploaded PDF."""

    document_id: str = Field(..., description="Unique uploaded document UUID.")
    patient_id: Optional[str] = Field(default=None, description="Optional patient identifier.")
    filename: str = Field(..., description="Sanitized PDF filename.")
    size_bytes: int = Field(..., description="Uploaded file size in bytes.")
    sha256: str = Field(..., description="SHA-256 hex digest.")
    bucket: str = Field(..., description="Supabase S3 bucket name.")
    object_key: str = Field(..., description="Object key in Supabase S3.")
    celery_task_id: Optional[str] = Field(default=None, description="Queued Celery task ID.")
    ingestion_status: str = Field(..., description="pending, queued, processing, ready, or failed.")
    ingestion_stage: Optional[str] = Field(
        default=None,
        description="Fine-grained pipeline stage: pending, queued, downloading, parsing, chunking, storing, ready, or failed.",
    )
    progress_pct: int = Field(
        default=0,
        ge=0,
        le=100,
        description="Estimated pipeline completion percentage (0-100).",
    )
    page_count: Optional[int] = Field(default=None, description="Parsed PDF page count.")
    chunk_count: Optional[int] = Field(default=None, description="Number of stored hybrid chunks.")
    error_message: Optional[str] = Field(default=None, description="Sanitized failure message.")
    uploaded_at: datetime = Field(..., description="UTC timestamp when uploaded.")
    processed_at: Optional[datetime] = Field(
        default=None,
        description="UTC timestamp when Docling parsing finished.",
    )
    embedding: DocumentEmbeddingProgress
    chunks: Optional[List[DocumentChunkOut]] = Field(
        default=None,
        description="Stored hybrid chunks (returned when include_chunks=true).",
    )


class PresignedUrlResponse(BaseModel):
    """Short-lived presigned URL for retrieving a stored PDF."""

    document_id: str = Field(..., description="Unique uploaded document UUID.")
    object_key: str = Field(..., description="Object key in Supabase S3.")
    url: str = Field(..., description="Time-limited presigned download URL.")
    expires_in_seconds: int = Field(..., description="URL expiration duration in seconds.")
