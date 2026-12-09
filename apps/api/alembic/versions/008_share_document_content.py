"""Share stored PDFs, chunks, and vectors across identical uploads.

Revision ID: 008_share_document_content
Revises: 007_add_chunk_embeddings
"""

from alembic import op
import sqlalchemy as sa


revision = "008_share_document_content"
down_revision = "007_add_chunk_embeddings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_contents",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("sha256", sa.String(64), nullable=False, unique=True),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("storage_bucket", sa.String(128), nullable=False),
        sa.Column("object_key", sa.String(512), nullable=False),
        sa.Column("legacy_locations", sa.JSON()),
        sa.Column("celery_task_id", sa.String(64)),
        sa.Column("ingestion_status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("ingestion_claim_id", sa.String(36)),
        sa.Column("ingestion_lease_until", sa.DateTime(timezone=True)),
        sa.Column("page_count", sa.Integer()),
        sa.Column("chunk_count", sa.Integer()),
        sa.Column("error_message", sa.Text()),
        sa.Column("processed_at", sa.DateTime(timezone=True)),
        sa.Column("embedding_status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("embedding_error_code", sa.String(40)),
        sa.Column("embedding_job_id", sa.String(36)),
        sa.Column("embedding_claim_id", sa.String(36)),
        sa.Column("embedding_lease_until", sa.DateTime(timezone=True)),
        sa.Column("embedding_updated_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("storage_bucket", "object_key", name="uq_document_contents_storage_object"),
    )
    op.add_column("uploaded_documents", sa.Column("content_id", sa.String(36)))
    op.add_column("document_chunks", sa.Column("content_id", sa.String(36)))

    # Keep the first recorded blob independently of which upload has the best artifact set.
    # Legacy locations allow storage verification and fallback without credentials in Alembic.
    op.execute("""
        CREATE TEMPORARY TABLE document_content_backfill ON COMMIT DROP AS
        WITH chunk_stats AS (
            SELECT document_id, count(*) AS total, count(*) FILTER (WHERE embedding IS NOT NULL) AS embedded
            FROM document_chunks GROUP BY document_id
        ), uploads AS (
            SELECT d.*, COALESCE(s.total, 0) AS total, COALESCE(s.embedded, 0) AS embedded
            FROM uploaded_documents d LEFT JOIN chunk_stats s ON s.document_id = d.id
        ), ranked AS (
            SELECT id, sha256,
                   first_value(id) OVER (
                       PARTITION BY sha256 ORDER BY created_at, id
                   ) AS first_id,
                   row_number() OVER (
                       PARTITION BY sha256
                       ORDER BY (total > 0 AND total = embedded) DESC, (total > 0) DESC,
                                (ingestion_status = 'ready') DESC, embedded DESC, total DESC, created_at, id
                   ) AS artifact_rank
            FROM uploads
        ), locations AS (
            SELECT sha256, json_agg(json_build_object('bucket', storage_bucket, 'key', object_key)
                                   ORDER BY created_at, id) AS locations
            FROM uploaded_documents GROUP BY sha256
        )
        SELECT a.first_id AS content_id, a.id AS artifact_id, a.sha256,
               u.total, u.embedded, l.locations
        FROM ranked a JOIN uploads u ON u.id = a.id JOIN locations l ON l.sha256 = a.sha256
        WHERE a.artifact_rank = 1
    """)
    op.execute("""
        INSERT INTO document_contents (
            id, sha256, content_type, size_bytes, storage_bucket, object_key, legacy_locations, created_at,
            ingestion_status, page_count, chunk_count, error_message, processed_at,
            embedding_status, embedding_error_code, embedding_updated_at
        )
        SELECT b.content_id, b.sha256, first.content_type, first.size_bytes, first.storage_bucket,
               first.object_key, b.locations, first.created_at,
               CASE WHEN b.total > 0 OR artifact.ingestion_status = 'ready' THEN 'ready'
                    WHEN artifact.ingestion_status = 'failed' THEN 'failed' ELSE 'pending' END,
               artifact.page_count,
               CASE WHEN b.total > 0 OR artifact.ingestion_status = 'ready' THEN b.total END,
               CASE WHEN b.total = 0 AND artifact.ingestion_status = 'failed' THEN artifact.error_message END,
               artifact.processed_at,
               CASE WHEN b.total > 0 AND b.total = b.embedded THEN 'ready'
                    WHEN b.total = 0 AND artifact.ingestion_status = 'ready' THEN 'skipped'
                    WHEN artifact.embedding_status IN ('cancelled', 'failed') THEN artifact.embedding_status
                    ELSE 'pending' END,
               CASE WHEN b.total = 0 AND artifact.ingestion_status = 'ready' THEN 'no_chunks'
                    WHEN b.total > b.embedded AND artifact.embedding_status = 'failed'
                    THEN artifact.embedding_error_code END,
               artifact.embedding_updated_at
        FROM document_content_backfill b
        JOIN uploaded_documents first ON first.id = b.content_id
        JOIN uploaded_documents artifact ON artifact.id = b.artifact_id
    """)
    op.execute("""
        UPDATE uploaded_documents d SET content_id = b.content_id
        FROM document_content_backfill b WHERE d.sha256 = b.sha256
    """)
    op.execute("""
        UPDATE document_chunks c SET content_id = b.content_id
        FROM document_content_backfill b WHERE c.document_id = b.artifact_id
    """)
    op.execute("DELETE FROM document_chunks WHERE content_id IS NULL")

    op.alter_column("uploaded_documents", "content_id", nullable=False)
    op.alter_column("document_chunks", "content_id", nullable=False)
    op.create_foreign_key(
        "fk_uploaded_documents_content_id", "uploaded_documents", "document_contents", ["content_id"], ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_document_chunks_content_id", "document_chunks", "document_contents", ["content_id"], ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_uploaded_documents_content_id", "uploaded_documents", ["content_id"])
    op.create_index("ix_document_contents_ingestion_status", "document_contents", ["ingestion_status"])
    op.create_unique_constraint("uq_document_chunks_content_idx", "document_chunks", ["content_id", "chunk_index"])

    op.drop_index("ix_document_chunks_missing_embedding", table_name="document_chunks")
    op.create_index(
        "ix_document_chunks_missing_embedding", "document_chunks", ["content_id", "chunk_index"],
        postgresql_where=sa.text("embedding IS NULL"),
    )
    # Dropping the old columns also removes their per-upload indexes and constraints.
    for column in ("document_id", "patient_id"):
        op.drop_column("document_chunks", column)
    for column in (
        "sha256", "content_type", "size_bytes", "storage_bucket", "object_key", "celery_task_id",
        "ingestion_status", "page_count", "chunk_count", "error_message", "processed_at",
        "embedding_status", "embedding_error_code", "embedding_job_id", "embedding_claim_id",
        "embedding_lease_until", "embedding_updated_at",
    ):
        op.drop_column("uploaded_documents", column)


def downgrade() -> None:
    raise RuntimeError("Revision 008 merges artifact rows. Restore the pre-migration database snapshot to roll back.")
