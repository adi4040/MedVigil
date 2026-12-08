"""add chunk vectors and resumable document embedding state

Revision ID: 007_add_chunk_embeddings
Revises: 006_add_document_chunks
"""

from alembic import op
import sqlalchemy as sa


revision = "007_add_chunk_embeddings"
down_revision = "006_add_document_chunks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    # Supabase can install pgvector in its extensions schema rather than on the search path.
    op.execute("""
        DO $$
        DECLARE vector_schema name;
        BEGIN
            SELECT n.nspname INTO STRICT vector_schema
            FROM pg_catalog.pg_extension AS e
            JOIN pg_catalog.pg_namespace AS n ON n.oid = e.extnamespace
            WHERE e.extname = 'vector';
            EXECUTE format(
                'ALTER TABLE document_chunks ADD COLUMN embedding %I.vector(1536)', vector_schema
            );
        END $$
    """)
    op.create_index(
        "ix_document_chunks_missing_embedding",
        "document_chunks",
        ["document_id", "chunk_index"],
        postgresql_where=sa.text("embedding IS NULL"),
    )
    op.add_column(
        "uploaded_documents",
        sa.Column("embedding_status", sa.String(24), nullable=False, server_default="pending"),
    )
    op.add_column("uploaded_documents", sa.Column("embedding_error_code", sa.String(40)))
    op.add_column("uploaded_documents", sa.Column("embedding_job_id", sa.String(36)))
    op.add_column("uploaded_documents", sa.Column("embedding_claim_id", sa.String(36)))
    op.add_column("uploaded_documents", sa.Column("embedding_lease_until", sa.DateTime(timezone=True)))
    op.add_column("uploaded_documents", sa.Column("embedding_updated_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    for column in (
        "embedding_updated_at", "embedding_lease_until", "embedding_claim_id", "embedding_job_id",
        "embedding_error_code", "embedding_status",
    ):
        op.drop_column("uploaded_documents", column)
    op.drop_index("ix_document_chunks_missing_embedding", table_name="document_chunks")
    op.drop_column("document_chunks", "embedding")
