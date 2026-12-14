from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import DocumentChunk, DocumentContent, UploadedDocument


@dataclass(frozen=True)
class RetrievedChunk:
    """Chunk matched by a retrieval strategy along with document attribution."""

    chunk_id: str
    document_id: Optional[str]
    document_name: str
    document_title: Optional[str]
    section_heading: Optional[str]
    page_number: Optional[int]
    chunk_index: int
    similarity: float
    content: str


def resolve_document_metadata(
    upload_filename: Optional[str],
    chunk: DocumentChunk,
) -> tuple[str, Optional[str], Optional[str]]:
    """Resolve display filename, document title, and section heading for a chunk."""
    metadata: dict[str, Any] = chunk.metadata_json if isinstance(chunk.metadata_json, dict) else {}
    meta_source = metadata.get("source")
    doc_name = (
        upload_filename
        or (meta_source.strip() if isinstance(meta_source, str) and meta_source.strip() else None)
        or "Unknown document"
    )
    raw_title = metadata.get("document_title")
    doc_title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
    raw_section = chunk.section_heading or metadata.get("section")
    section = raw_section.strip() if isinstance(raw_section, str) and raw_section.strip() else None
    return doc_name, doc_title, section


def upload_subqueries():
    """Return correlated scalar subqueries for latest upload receipt ID and filename per content."""
    latest_doc_id = (
        select(UploadedDocument.id)
        .where(UploadedDocument.content_id == DocumentContent.id)
        .order_by(UploadedDocument.created_at.desc(), UploadedDocument.id.desc())
        .limit(1)
        .correlate(DocumentContent)
        .scalar_subquery()
    )
    latest_filename = (
        select(UploadedDocument.original_filename)
        .where(UploadedDocument.content_id == DocumentContent.id)
        .order_by(UploadedDocument.created_at.desc(), UploadedDocument.id.desc())
        .limit(1)
        .correlate(DocumentContent)
        .scalar_subquery()
    )
    return latest_doc_id, latest_filename


async def hydrate_chunks(
    db: AsyncSession,
    candidates: Sequence[tuple[str, float]],
    top_k: int = 5,
    *,
    score_decimals: int = 4,
) -> list[RetrievedChunk]:
    """Fetch full chunk payloads and document metadata for ranked (chunk_id, score) pairs."""
    if not candidates or top_k <= 0:
        return []

    candidate_ids = [chunk_id for chunk_id, _ in candidates]
    latest_doc_id, latest_filename = upload_subqueries()
    stmt = (
        select(
            DocumentChunk,
            latest_doc_id.label("document_id"),
            latest_filename.label("document_name"),
        )
        .join(DocumentContent, DocumentChunk.content_id == DocumentContent.id)
        .where(
            DocumentChunk.id.in_(candidate_ids),
            DocumentContent.ingestion_status == "ready",
        )
    )
    rows = (await db.execute(stmt)).all()
    by_id = {
        chunk.id: (chunk, document_id, document_name)
        for chunk, document_id, document_name in rows
    }

    results: list[RetrievedChunk] = []
    for chunk_id, score in candidates:
        row = by_id.get(chunk_id)
        if row is None:
            continue
        chunk, document_id, document_name = row
        doc_name, doc_title, section = resolve_document_metadata(document_name, chunk)
        results.append(
            RetrievedChunk(
                chunk_id=chunk.id,
                document_id=document_id,
                document_name=doc_name,
                document_title=doc_title,
                section_heading=section,
                page_number=chunk.page_number,
                chunk_index=chunk.chunk_index,
                similarity=round(score, score_decimals),
                content=chunk.content,
            )
        )
        if len(results) >= top_k:
            break
    return results
