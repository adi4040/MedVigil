from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field


class PdfUploadResponse(BaseModel):
    """Metadata returned after uploading a PDF to Supabase S3."""

    document_id: str = Field(..., description="Unique uploaded document UUID.")
    patient_id: Optional[str] = Field(default=None, description="Optional patient identifier.")
    filename: str = Field(..., description="Sanitized PDF filename.")
    content_type: str = Field(..., description="MIME content type.")
    size_bytes: int = Field(..., description="Uploaded file size in bytes.")
    sha256: str = Field(..., description="SHA-256 hex digest of file contents.")
    bucket: str = Field(..., description="Supabase S3 bucket name.")
    object_key: str = Field(..., description="Object key in Supabase S3.")
    uploaded_at: datetime = Field(..., description="UTC timestamp when stored.")


class PresignedUrlResponse(BaseModel):
    """Short-lived presigned URL for retrieving a stored PDF."""

    document_id: str = Field(..., description="Unique uploaded document UUID.")
    object_key: str = Field(..., description="Object key in Supabase S3.")
    url: str = Field(..., description="Time-limited presigned download URL.")
    expires_in_seconds: int = Field(..., description="URL expiration duration in seconds.")
