"""create uploaded_documents table

Revision ID: 005_create_uploaded_documents
Revises: 004_make_scr_nullable
Create Date: 2026-12-07

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "005_create_uploaded_documents"
down_revision: Union[str, None] = "004_make_scr_nullable"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "uploaded_documents",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("patient_id", sa.String(length=64), nullable=True),
        sa.Column("original_filename", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("storage_bucket", sa.String(length=128), nullable=False),
        sa.Column("object_key", sa.String(length=512), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("object_key"),
    )
    op.create_index("ix_uploaded_documents_patient_id", "uploaded_documents", ["patient_id"])
    op.create_index("ix_uploaded_documents_sha256", "uploaded_documents", ["sha256"])


def downgrade() -> None:
    op.drop_index("ix_uploaded_documents_sha256", table_name="uploaded_documents")
    op.drop_index("ix_uploaded_documents_patient_id", table_name="uploaded_documents")
    op.drop_table("uploaded_documents")
