from datetime import datetime
from typing import Any, Dict, List, Optional
import uuid

from pgvector.sqlalchemy import VECTOR
from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


EMBEDDING_DIMENSIONS = 1536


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
    celery_task_id: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        doc="Celery task ID published to Redis for document parsing.",
    )
    ingestion_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="pending",
        index=True,
        doc="Ingestion pipeline state: pending, queued, processing, ready, or failed.",
    )
    page_count: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        doc="Number of PDF pages parsed by Docling.",
    )
    chunk_count: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        doc="Number of hybrid chunks stored for this document.",
    )
    error_message: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        doc="Sanitized ingestion failure reason, if failed.",
    )
    processed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        doc="UTC timestamp when parsing & chunking completed.",
    )
    embedding_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="pending", server_default="pending"
    )
    embedding_error_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    embedding_job_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    embedding_claim_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    embedding_lease_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    embedding_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        doc="Record creation timestamp.",
    )

    chunks: Mapped[List["DocumentChunk"]] = relationship(
        "DocumentChunk",
        back_populates="document",
        cascade="all, delete-orphan",
        order_by="DocumentChunk.chunk_index",
        lazy="select",
    )


class DocumentChunk(Base):
    """Structured Docling HybridChunker text chunk stored in PostgreSQL."""

    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_document_chunks_doc_idx"),
        Index(
            "ix_document_chunks_missing_embedding",
            "document_id",
            "chunk_index",
            postgresql_where=text("embedding IS NULL"),
            sqlite_where=text("embedding IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
        doc="Unique chunk identifier (UUID).",
    )
    document_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("uploaded_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        doc="Parent uploaded_documents.id foreign key.",
    )
    patient_id: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        index=True,
        doc="Denormalized patient_id for filtered chunk lookup.",
    )
    chunk_index: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        doc="Zero-based chunk order within the document.",
    )
    page_number: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        doc="First PDF page number associated with this chunk.",
    )
    section_heading: Mapped[Optional[str]] = mapped_column(
        String(512),
        nullable=True,
        doc="Document section heading hierarchy from Docling.",
    )
    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        doc="Contextualized chunk text produced by HybridChunker.",
    )
    embedding: Mapped[Optional[list[float]]] = mapped_column(
        VECTOR(EMBEDDING_DIMENSIONS), nullable=True, deferred=True
    )
    token_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        doc="Approximate or tokenizer token count of content.",
    )
    metadata_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(
        JSON,
        nullable=True,
        doc="Additional Docling provenance metadata (headings, labels, page numbers).",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        doc="Chunk creation timestamp.",
    )

    document: Mapped["UploadedDocument"] = relationship(
        "UploadedDocument",
        back_populates="chunks",
    )
