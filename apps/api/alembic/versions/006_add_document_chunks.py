"""add document ingestion status and document_chunks table

Revision ID: 006_add_document_chunks
Revises: 005_create_uploaded_documents
Create Date: 2026-12-07

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "006_add_document_chunks"
down_revision: Union[str, None] = "005_create_uploaded_documents"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("uploaded_documents", sa.Column("celery_task_id", sa.String(length=64), nullable=True))
    op.add_column(
        "uploaded_documents",
        sa.Column(
            "ingestion_status",
            sa.String(length=24),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
    )
    op.add_column("uploaded_documents", sa.Column("page_count", sa.Integer(), nullable=True))
    op.add_column("uploaded_documents", sa.Column("chunk_count", sa.Integer(), nullable=True))
    op.add_column("uploaded_documents", sa.Column("error_message", sa.Text(), nullable=True))
    op.add_column("uploaded_documents", sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_uploaded_documents_ingestion_status", "uploaded_documents", ["ingestion_status"])

    op.create_table(
        "document_chunks",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("document_id", sa.String(length=36), nullable=False),
        sa.Column("patient_id", sa.String(length=64), nullable=True),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=True),
        sa.Column("section_heading", sa.String(length=512), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["document_id"], ["uploaded_documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", "chunk_index", name="uq_document_chunks_doc_idx"),
    )
    op.create_index("ix_document_chunks_document_id", "document_chunks", ["document_id"])
    op.create_index("ix_document_chunks_patient_id", "document_chunks", ["patient_id"])


def downgrade() -> None:
    op.drop_index("ix_document_chunks_patient_id", table_name="document_chunks")
    op.drop_index("ix_document_chunks_document_id", table_name="document_chunks")
    op.drop_table("document_chunks")

    op.drop_index("ix_uploaded_documents_ingestion_status", table_name="uploaded_documents")
    op.drop_column("uploaded_documents", "processed_at")
    op.drop_column("uploaded_documents", "error_message")
    op.drop_column("uploaded_documents", "chunk_count")
    op.drop_column("uploaded_documents", "page_count")
    op.drop_column("uploaded_documents", "ingestion_status")
    op.drop_column("uploaded_documents", "celery_task_id")
