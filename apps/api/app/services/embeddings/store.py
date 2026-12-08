from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import and_, bindparam, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.models.document import DocumentChunk, UploadedDocument
from app.services.embeddings.jobs import RUNNING_STATES, chunk_counts, expired_lease_clause, utcnow


LEASE_SECONDS = 30


@dataclass(frozen=True)
class ChunkToEmbed:
    id: str
    index: int
    title: str
    content: str


class EmbeddingJobStore:
    """Short transactions guarded by the current job and its worker's expiring claim."""

    def __init__(self, session_factory: sessionmaker, document_id: str, job_id: str):
        self._sessions = session_factory
        self._document_id = document_id
        self._job_id = job_id
        self._claim_id = str(uuid4())
        self._job = and_(
            UploadedDocument.id == document_id,
            UploadedDocument.ingestion_status == "ready",
            UploadedDocument.embedding_job_id == job_id,
        )

    def claim(self) -> str | None:
        now = utcnow()
        with self._sessions.begin() as session:
            return session.scalar(
                update(UploadedDocument)
                .where(
                    self._job,
                    or_(
                        UploadedDocument.embedding_status == "queued",
                        and_(UploadedDocument.embedding_status.in_(RUNNING_STATES), expired_lease_clause(now)),
                    ),
                )
                .values(
                    embedding_status="processing",
                    embedding_error_code=None,
                    embedding_claim_id=self._claim_id,
                    embedding_lease_until=now + timedelta(seconds=LEASE_SECONDS),
                    embedding_updated_at=now,
                )
                .returning(UploadedDocument.original_filename)
            )

    def _owned(self, now):
        return and_(
            self._job,
            UploadedDocument.embedding_claim_id == self._claim_id,
            UploadedDocument.embedding_status.in_(RUNNING_STATES),
            UploadedDocument.embedding_lease_until > now,
        )

    def load_batch(self, after_index: int, limit: int, filename: str) -> list[ChunkToEmbed]:
        with self._sessions() as session:
            rows = session.execute(
                select(DocumentChunk.id, DocumentChunk.chunk_index, DocumentChunk.content, DocumentChunk.metadata_json)
                .join(UploadedDocument, DocumentChunk.document_id == UploadedDocument.id)
                .where(self._owned(utcnow()), DocumentChunk.embedding.is_(None), DocumentChunk.chunk_index > after_index)
                .order_by(DocumentChunk.chunk_index)
                .limit(limit)
            ).all()

        batch = []
        for chunk_id, index, content, metadata in rows:
            title = metadata.get("document_title") if isinstance(metadata, dict) else None
            title = title.strip() if isinstance(title, str) else ""
            batch.append(ChunkToEmbed(chunk_id, index, title or filename.strip() or "none", content))
        return batch

    def _renew(self, session: Session, retry_code: str | None, has_progress: bool = False) -> bool:
        now = utcnow()
        values = {
            "embedding_status": "retrying" if retry_code else "processing",
            "embedding_error_code": retry_code,
            "embedding_lease_until": now + timedelta(seconds=LEASE_SECONDS),
        }
        if has_progress:
            values["embedding_updated_at"] = now

        return session.scalar(
            update(UploadedDocument)
            .where(self._owned(now))
            .values(**values)
            .returning(UploadedDocument.id)
        ) is not None

    def save_batch(self, vectors: list[tuple[str, list[float]]], retry_code: str | None) -> bool:
        with self._sessions.begin() as session:
            # The UPDATE also locks the document row until the vector writes commit, so Cancel
            # and Continue cannot slip in between ownership verification and the chunk updates.
            if not self._renew(session, retry_code, has_progress=bool(vectors)):
                return False
            if vectors:
                table = DocumentChunk.__table__
                session.execute(
                    update(table)
                    .where(
                        table.c.document_id == self._document_id,
                        table.c.id == bindparam("target_chunk_id"),
                        table.c.embedding.is_(None),
                    )
                    .values(embedding=bindparam("vector_values")),
                    [{"target_chunk_id": chunk_id, "vector_values": vector} for chunk_id, vector in vectors],
                )
            return True

    def finish(self, error_code: str | None) -> str | None:
        with self._sessions.begin() as session:
            if not self._renew(session, None):
                return None

            counts = session.execute(chunk_counts([self._document_id])).one_or_none()
            if counts is None:
                status, error_code = "skipped", "no_chunks"
            elif counts.embedded == counts.total:
                status, error_code = "ready", None
            else:
                status, error_code = "failed", error_code or "worker_error"

            session.execute(
                update(UploadedDocument)
                .where(self._job)
                .values(
                    embedding_status=status,
                    embedding_error_code=error_code,
                    embedding_job_id=None,
                    embedding_claim_id=None,
                    embedding_lease_until=None,
                    embedding_updated_at=utcnow(),
                )
            )
            return status
