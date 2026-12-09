"""Verify shared PDF locations and recover unpublished ingestion jobs after migration."""

import argparse

from sqlalchemy import select

from app.db.session import get_sync_session_factory
from app.models.document import DocumentContent
from app.services.ingestion.state import release_unpublished_ingestion, reserve_ingestion
from app.services.storage import get_supabase_s3_client
from app.services.storage.document_files import find_stored_pdf
from app.workers.tasks import publish_ingestion_job


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue-pending", action="store_true", help="Queue content with pending or expired ingestion.")
    args = parser.parse_args()

    sessions = get_sync_session_factory()
    storage = get_supabase_s3_client()
    cursor = ""
    verified = missing = queued = dispatch_errors = 0
    while True:
        with sessions.begin() as session:
            content = session.scalar(
                select(DocumentContent).where(DocumentContent.id > cursor)
                .order_by(DocumentContent.id).limit(1).with_for_update()
            )
            if content is None:
                break
            cursor = content.id
            location = find_stored_pdf(storage, content, oldest_first=True)
            if location is None:
                missing += 1
                print(f"No verified PDF for content {content.id}.")
                continue
            content.storage_bucket, content.object_key = location
            verified += 1
            task_id = reserve_ingestion(content) if args.queue_pending else None

        if task_id:
            try:
                publish_ingestion_job(cursor, task_id)
                queued += 1
            except Exception:
                with sessions.begin() as session:
                    session.execute(release_unpublished_ingestion(cursor, task_id))
                dispatch_errors += 1
                break

    print(f"PDFs verified: {verified}; missing: {missing}; ingestion jobs queued: {queued}; dispatch errors: {dispatch_errors}.")
    if missing or dispatch_errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
