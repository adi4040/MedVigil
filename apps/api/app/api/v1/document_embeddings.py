import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.session import get_db
from app.models.document import DocumentContent, UploadedDocument
from app.schemas.documents import DocumentEmbeddingJob, DocumentEmbeddingJobsResponse, DocumentEmbeddingProgress
from app.services.embeddings.jobs import (
    chunk_counts,
    embedding_progress,
    missing_chunks,
    record_dispatch_failure,
    reset_embedding_job,
)
from app.workers.embedding_tasks import publish_embedding_job


router = APIRouter()


async def read_embedding_progress(db: AsyncSession, content: DocumentContent) -> DocumentEmbeddingProgress:
    if content.ingestion_status != "ready":
        return embedding_progress(content, 0, 0)
    counts = (await db.execute(chunk_counts([content.id]))).one_or_none()
    return embedding_progress(content, counts.total, counts.embedded) if counts else embedding_progress(content, 0, 0)


@router.get("/embedding-jobs", response_model=DocumentEmbeddingJobsResponse)
async def list_document_embedding_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> DocumentEmbeddingJobsResponse:
    """List unfinished embedding jobs and their committed progress, including cancelled jobs that can resume."""
    candidate = aliased(UploadedDocument)
    first_upload_id = (
        select(candidate.id)
        .where(candidate.content_id == DocumentContent.id)
        .order_by(candidate.created_at, candidate.id)
        .limit(1)
        .correlate(DocumentContent)
        .scalar_subquery()
    )
    docs = (await db.execute(
        select(UploadedDocument, DocumentContent)
        .select_from(DocumentContent)
        .join(UploadedDocument, UploadedDocument.id == first_upload_id)
        .where(
            DocumentContent.ingestion_status == "ready",
            DocumentContent.embedding_status.not_in(("ready", "skipped")),
            missing_chunks(DocumentContent.id),
        )
        .order_by(
            (DocumentContent.embedding_status == "cancelled").asc(),
            func.coalesce(
                DocumentContent.embedding_updated_at, DocumentContent.processed_at, DocumentContent.created_at
            ).desc(),
            DocumentContent.id,
        )
        .offset(offset)
        .limit(limit + 1)
    )).all()
    page = docs[:limit]
    if not page:
        return DocumentEmbeddingJobsResponse(items=[], has_more=False)

    counts = {
        row.content_id: (row.total, row.embedded)
        for row in await db.execute(chunk_counts([content.id for _, content in page]))
    }
    jobs = []
    for doc, content in page:
        progress = embedding_progress(content, *counts.get(content.id, (0, 0)))
        if progress.status not in ("ready", "skipped"):
            jobs.append(DocumentEmbeddingJob(document_id=doc.id, filename=doc.original_filename, embedding=progress))
    return DocumentEmbeddingJobsResponse(items=jobs, has_more=len(docs) > limit)


async def _change_embedding_job(
    document_id: str, action: Literal["continue", "cancel"], db: AsyncSession
) -> DocumentEmbeddingJob:
    row = (await db.execute(
        select(UploadedDocument, DocumentContent)
        .join(DocumentContent, DocumentContent.id == UploadedDocument.content_id)
        .where(UploadedDocument.id == document_id)
        .with_for_update(of=DocumentContent)
    )).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
    doc, content = row

    progress = await read_embedding_progress(db, content)
    allowed = progress.can_continue if action == "continue" else progress.can_cancel
    if not allowed:
        # Return the current state for stale UI actions and double clicks.
        return DocumentEmbeddingJob(document_id=doc.id, filename=doc.original_filename, embedding=progress)

    job_id = reset_embedding_job(content, "queued" if action == "continue" else "cancelled")
    await db.commit()
    if job_id and not await asyncio.to_thread(publish_embedding_job, content.id, job_id):
        await db.execute(record_dispatch_failure(content.id, job_id))
        await db.commit()

    await db.refresh(content)
    return DocumentEmbeddingJob(
        document_id=doc.id, filename=doc.original_filename, embedding=await read_embedding_progress(db, content)
    )


@router.post("/{document_id}/embeddings/continue", response_model=DocumentEmbeddingJob)
async def continue_document_embeddings(document_id: str, db: AsyncSession = Depends(get_db)) -> DocumentEmbeddingJob:
    """Queue the remaining chunks of an unfinished embedding job."""
    return await _change_embedding_job(document_id, "continue", db)


@router.post("/{document_id}/embeddings/cancel", response_model=DocumentEmbeddingJob)
async def cancel_document_embeddings(document_id: str, db: AsyncSession = Depends(get_db)) -> DocumentEmbeddingJob:
    """Cancel future embedding work for this document and keep committed vectors."""
    return await _change_embedding_job(document_id, "cancel", db)
