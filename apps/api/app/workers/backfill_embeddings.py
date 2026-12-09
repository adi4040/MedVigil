"""Queue existing parsed documents without downloading or reparsing their PDFs."""

import argparse

from sqlalchemy import and_, or_, select

from app.db.session import get_sync_session_factory
from app.models.document import DocumentContent, UploadedDocument
from app.services.embeddings.jobs import (
    RUNNING_STATES,
    expired_lease_clause,
    lease_expired,
    missing_chunks,
    reset_embedding_job,
    utcnow,
)
from app.workers.embedding_tasks import dispatch_embedding_job


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--document-id", help="Continue a specific job, including a queued, failed, or cancelled job.")
    parser.add_argument("--limit", type=int, default=100, help="Maximum number of documents to queue.")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")

    sessions = get_sync_session_factory()
    cursor = ""
    queued = failed = 0
    for _ in range(1 if args.document_id else args.limit):
        with sessions.begin() as session:
            scope = (
                DocumentContent.id == select(UploadedDocument.content_id).where(
                    UploadedDocument.id == args.document_id
                ).scalar_subquery() if args.document_id else or_(
                    DocumentContent.embedding_status == "pending",
                    and_(DocumentContent.embedding_status.in_(RUNNING_STATES), expired_lease_clause(utcnow())),
                )
            )
            doc = session.scalar(
                select(DocumentContent)
                .where(
                    scope,
                    DocumentContent.id > cursor,
                    DocumentContent.ingestion_status == "ready",
                    missing_chunks(DocumentContent.id),
                )
                .order_by(DocumentContent.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if doc is None or (doc.embedding_status in RUNNING_STATES and not lease_expired(doc)):
                break
            cursor = doc.id
            job_id = reset_embedding_job(doc, "queued")

        assert job_id is not None
        if dispatch_embedding_job(sessions, cursor, job_id):
            queued += 1
        else:
            failed += 1
            break

    print(f"Embedding jobs queued: {queued}; dispatch errors: {failed}.")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
