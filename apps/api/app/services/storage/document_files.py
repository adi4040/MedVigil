import asyncio
from collections.abc import Iterator
import hashlib
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import DocumentContent, UploadedDocument
from app.services.storage.supabase_s3 import StoredPdfMissing, SupabaseS3StorageClient


def object_locations(content: DocumentContent, *, oldest_first: bool = False) -> Iterator[tuple[str, str]]:
    canonical = (content.storage_bucket, content.object_key)
    legacy = [(entry["bucket"], entry["key"]) for entry in content.legacy_locations or []]
    locations = [*legacy, canonical] if oldest_first else [canonical, *legacy]
    yield from dict.fromkeys(locations)


def find_stored_pdf(
    storage: SupabaseS3StorageClient, content: DocumentContent, *, oldest_first: bool = False
) -> tuple[str, str] | None:
    for bucket, key in object_locations(content, oldest_first=oldest_first):
        if storage.pdf_exists(bucket, key, content.sha256, content.size_bytes):
            return bucket, key
    return None


def read_stored_pdf(storage: SupabaseS3StorageClient, content: DocumentContent) -> bytes:
    for bucket, key in object_locations(content):
        try:
            return storage.read_pdf(bucket, key)
        except StoredPdfMissing:
            continue
    raise StoredPdfMissing


def download_stored_pdf(storage: SupabaseS3StorageClient, content: DocumentContent, path: str) -> None:
    for bucket, key in object_locations(content):
        try:
            storage.download_to_file_sync(bucket, key, path)
            return
        except StoredPdfMissing:
            continue
    raise StoredPdfMissing


async def register_upload(
    db: AsyncSession,
    storage: SupabaseS3StorageClient,
    data: bytes,
    filename: str,
    patient_id: str | None,
) -> tuple[UploadedDocument, DocumentContent, bool]:
    """Find the original object or write it once under a lock for this digest."""
    digest = hashlib.sha256(data).hexdigest()
    key = f"documents/by-sha256/{digest}.pdf"
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    await db.execute(
        insert(DocumentContent)
        .values(id=str(uuid4()), sha256=digest, size_bytes=len(data), storage_bucket=storage.bucket, object_key=key)
        # Concurrent inserts of the same digest also contend on the unique S3 key.
        .on_conflict_do_nothing()
    )
    content = (await db.scalars(
        select(DocumentContent).where(DocumentContent.sha256 == digest).with_for_update()
    )).one()

    # Keep the lock until both the object check/write and receipt commit. The stable key
    # also recovers an S3 write if its original database transaction never committed.
    location = await asyncio.to_thread(find_stored_pdf, storage, content)
    if location is None:
        location = (content.storage_bucket, key)
        if location not in set(object_locations(content)) and await asyncio.to_thread(
            storage.pdf_exists, *location, digest, len(data)
        ):
            reused = True
        else:
            await asyncio.to_thread(storage.put_pdf, *location, data, digest)
            reused = False
    else:
        reused = True
    content.storage_bucket, content.object_key = location

    receipt = UploadedDocument(content=content, original_filename=filename, patient_id=patient_id)
    db.add(receipt)
    return receipt, content, reused
