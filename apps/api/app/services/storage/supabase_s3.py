import asyncio
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
from typing import Any, Dict, Optional
import uuid

from app.core.config import settings


class StorageConfigurationError(RuntimeError):
    """Raised when required Supabase S3 storage configuration is missing."""


class PdfValidationError(ValueError):
    """Raised when an uploaded file fails PDF type, header, or size checks."""

    def __init__(self, message: str, *, is_too_large: bool = False):
        super().__init__(message)
        self.is_too_large = is_too_large


_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9_-]+")
_ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "application/x-pdf",
    "application/octet-stream",
}


def sanitize_pdf_filename(filename: Optional[str]) -> str:
    """Sanitize a client-supplied filename and enforce a .pdf extension."""
    raw_name = Path(filename or "document.pdf").name.strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", raw_name).strip("._")
    if not cleaned:
        cleaned = "document.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned = f"{cleaned}.pdf"
    return cleaned[:180]


def validate_pdf_bytes(
    data: bytes,
    filename: Optional[str],
    content_type: Optional[str],
    max_bytes: int,
) -> str:
    """Validate uploaded PDF bytes, extension, MIME type, and %PDF- magic header."""
    if not data:
        raise PdfValidationError("Uploaded PDF file is empty.")

    if len(data) > max_bytes:
        max_mb = round(max_bytes / (1024 * 1024), 2)
        raise PdfValidationError(
            f"PDF exceeds maximum allowed size of {max_mb} MB.",
            is_too_large=True,
        )

    raw_name = Path(filename or "").name.strip()
    if not raw_name.lower().endswith(".pdf"):
        raise PdfValidationError("Only .pdf files are allowed.")

    if content_type:
        base_mime = content_type.split(";")[0].strip().lower()
        if base_mime and base_mime not in _ALLOWED_CONTENT_TYPES:
            raise PdfValidationError("Invalid content type; expected application/pdf.")

    if b"%PDF-" not in data[:1024]:
        raise PdfValidationError("File content is not a valid PDF document.")

    return sanitize_pdf_filename(raw_name)


def build_object_key(safe_filename: str, patient_id: Optional[str] = None) -> str:
    """Generate a collision-free S3 object key scoped by date and optional patient_id."""
    now = datetime.now(timezone.utc)
    prefix = f"{now:%Y}/{now:%m}"
    unique_name = f"{uuid.uuid4().hex}_{safe_filename}"

    if patient_id and patient_id.strip():
        safe_pid = _SAFE_SEGMENT_RE.sub("_", patient_id.strip()).strip("_") or "unknown"
        return f"patients/{safe_pid[:64]}/{prefix}/{unique_name}"
    return f"uploads/{prefix}/{unique_name}"


class SupabaseS3StorageClient:
    """S3-compatible storage client targeting Supabase Storage S3."""

    def __init__(
        self,
        *,
        endpoint_url: Optional[str] = None,
        region_name: Optional[str] = None,
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        bucket: Optional[str] = None,
        s3_client: Optional[Any] = None,
    ):
        self.bucket = (bucket or settings.SUPABASE_S3_BUCKET or "").strip()
        if not self.bucket:
            raise StorageConfigurationError("Supabase S3 bucket is not configured.")

        if s3_client is not None:
            self._s3 = s3_client
            return

        resolved_endpoint = (endpoint_url or settings.SUPABASE_S3_ENDPOINT_URL or "").strip()
        resolved_region = (region_name or settings.SUPABASE_S3_REGION or "us-east-1").strip()
        resolved_key = (access_key_id or settings.SUPABASE_S3_ACCESS_KEY_ID or "").strip()
        resolved_secret = (secret_access_key or settings.SUPABASE_S3_SECRET_ACCESS_KEY or "").strip()

        if not resolved_endpoint or not resolved_key or not resolved_secret:
            raise StorageConfigurationError(
                "Supabase S3 storage credentials and endpoint URL are not configured."
            )

        import boto3
        from botocore.config import Config

        self._s3 = boto3.client(
            "s3",
            endpoint_url=resolved_endpoint,
            region_name=resolved_region,
            aws_access_key_id=resolved_key,
            aws_secret_access_key=resolved_secret,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
            ),
        )

    async def upload_pdf(
        self,
        *,
        data: bytes,
        filename: Optional[str],
        content_type: Optional[str] = "application/pdf",
        patient_id: Optional[str] = None,
        max_bytes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Validate and upload PDF bytes to Supabase S3 without blocking the event loop."""
        limit = max_bytes if max_bytes is not None else settings.PDF_MAX_UPLOAD_BYTES
        safe_filename = validate_pdf_bytes(data, filename, content_type, limit)
        object_key = build_object_key(safe_filename, patient_id=patient_id)
        sha256_hex = hashlib.sha256(data).hexdigest()

        metadata = {"sha256": sha256_hex}
        if patient_id and patient_id.strip():
            metadata["patient_id"] = patient_id.strip()[:64]

        response = await asyncio.to_thread(
            self._s3.put_object,
            Bucket=self.bucket,
            Key=object_key,
            Body=data,
            ContentType="application/pdf",
            Metadata=metadata,
        )

        raw_etag = response.get("ETag") if isinstance(response, dict) else None
        etag = raw_etag.strip('"') if isinstance(raw_etag, str) else None

        return {
            "bucket": self.bucket,
            "object_key": object_key,
            "original_filename": safe_filename,
            "content_type": "application/pdf",
            "size_bytes": len(data),
            "sha256": sha256_hex,
            "etag": etag,
        }

    async def create_presigned_download_url(
        self,
        object_key: str,
        expires_in: int = 300,
    ) -> str:
        """Generate a short-lived presigned GET URL for a stored PDF object."""
        return await asyncio.to_thread(
            self._s3.generate_presigned_url,
            "get_object",
            Params={"Bucket": self.bucket, "Key": object_key},
            ExpiresIn=expires_in,
        )

    def download_to_file_sync(self, object_key: str, destination_path: str) -> None:
        """Synchronously download an S3 object to a local file path (for Celery workers)."""
        self._s3.download_file(self.bucket, object_key, destination_path)

    async def download_to_file(self, object_key: str, destination_path: str) -> None:
        """Asynchronously download an S3 object to a local file path."""
        await asyncio.to_thread(self.download_to_file_sync, object_key, destination_path)


def get_supabase_s3_client() -> SupabaseS3StorageClient:
    """FastAPI dependency returning a configured Supabase S3 storage client."""
    return SupabaseS3StorageClient()
