import hashlib
from pathlib import Path
import re
from typing import Any, Optional

from botocore.exceptions import ClientError

from app.core.config import settings


class StorageConfigurationError(RuntimeError):
    """Raised when required Supabase S3 storage configuration is missing."""


class StoredPdfMissing(FileNotFoundError):
    """The registered S3 object does not exist."""


class PdfValidationError(ValueError):
    """Raised when an uploaded file fails PDF type, header, or size checks."""

    def __init__(self, message: str, *, is_too_large: bool = False):
        super().__init__(message)
        self.is_too_large = is_too_large


_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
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


def _missing_key(exc: ClientError) -> bool:
    return str(exc.response.get("Error", {}).get("Code")) in {"404", "NoSuchKey", "NotFound"}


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
                connect_timeout=5,
                read_timeout=30,
                retries={"mode": "standard", "total_max_attempts": 3},
            ),
        )

    def pdf_exists(self, bucket: str, object_key: str, sha256: str, size: int) -> bool:
        try:
            info = self._s3.head_object(Bucket=bucket, Key=object_key)
        except ClientError as exc:
            if _missing_key(exc):
                return False
            raise
        if info.get("ContentLength") != size:
            return False
        stored_hash = (info.get("Metadata") or {}).get("sha256")
        if stored_hash:
            return stored_hash == sha256
        # Older objects may not have custom S3 metadata. Verify the bytes before reusing them.
        try:
            return hashlib.sha256(self.read_pdf(bucket, object_key)).hexdigest() == sha256
        except StoredPdfMissing:
            return False

    def put_pdf(self, bucket: str, object_key: str, data: bytes, sha256: str) -> None:
        self._s3.put_object(
            Bucket=bucket,
            Key=object_key,
            Body=data,
            ContentType="application/pdf",
            Metadata={"sha256": sha256},
        )

    def read_pdf(self, bucket: str, object_key: str) -> bytes:
        try:
            body = self._s3.get_object(Bucket=bucket, Key=object_key)["Body"]
        except ClientError as exc:
            if _missing_key(exc):
                raise StoredPdfMissing from None
            raise
        try:
            return body.read()
        finally:
            body.close()

    def download_to_file_sync(self, bucket: str, object_key: str, destination_path: str) -> None:
        try:
            self._s3.download_file(bucket, object_key, destination_path)
        except ClientError as exc:
            if _missing_key(exc):
                raise StoredPdfMissing from None
            raise


def get_supabase_s3_client() -> SupabaseS3StorageClient:
    """FastAPI dependency returning a configured Supabase S3 storage client."""
    return SupabaseS3StorageClient()
