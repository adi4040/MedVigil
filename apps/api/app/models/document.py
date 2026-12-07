from datetime import datetime
from typing import Optional
import uuid

from sqlalchemy import DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class UploadedDocument(Base):
    """Metadata record for PDF clinical documents stored in Supabase S3."""

    __tablename__ = "uploaded_documents"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
        doc="Unique document identifier (UUID).",
    )
    patient_id: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        index=True,
        doc="Optional associated patient identifier.",
    )
    original_filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        doc="Sanitized PDF filename.",
    )
    content_type: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="application/pdf",
        doc="MIME content type.",
    )
    size_bytes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Uploaded file size in bytes.",
    )
    sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
        doc="Hex-encoded SHA-256 checksum of uploaded PDF bytes.",
    )
    storage_bucket: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        doc="Supabase S3 bucket name.",
    )
    object_key: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        unique=True,
        doc="Unique S3 object key within the bucket.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        doc="Record creation timestamp.",
    )
