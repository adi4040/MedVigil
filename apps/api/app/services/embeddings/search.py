from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import DocumentChunk, DocumentContent, UploadedDocument


@dataclass(frozen=True)
class RetrievedChunk:
    """Chunk matched by pgvector cosine similarity along with document attribution."""

    chunk_id: str
    document_id: Optional[str]
    document_name: str
    document_title: Optional[str]
    section_heading: Optional[str]
    page_number: Optional[int]
    chunk_index: int
    similarity: float
    content: str


def _resolve_document_metadata(
    upload_filename: Optional[str],
    chunk: DocumentChunk,
) -> tuple[str, Optional[str], Optional[str]]:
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


def _upload_subqueries():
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


def build_cosine_search_query(query_vector: Sequence[float], top_k: int = 5) -> Select[Any]:
    """Build a pgvector cosine-distance query over ingested and embedded chunks."""
    query_list = [float(x) for x in query_vector]
    latest_doc_id, latest_filename = _upload_subqueries()
    distance_expr = DocumentChunk.embedding.cosine_distance(query_list).label("distance")

    return (
        select(
            DocumentChunk,
            latest_doc_id.label("document_id"),
            latest_filename.label("document_name"),
            distance_expr,
        )
        .join(DocumentContent, DocumentChunk.content_id == DocumentContent.id)
        .where(
            DocumentContent.ingestion_status == "ready",
            DocumentChunk.embedding.is_not(None),
        )
        .order_by(distance_expr.asc(), DocumentChunk.chunk_index.asc())
        .limit(top_k)
    )


async def search_similar_chunks(
    db: AsyncSession,
    query_vector: Sequence[float],
    top_k: int = 5,
) -> list[RetrievedChunk]:
    """Return top-k document chunks ordered by pgvector cosine similarity."""
    stmt = build_cosine_search_query(query_vector=query_vector, top_k=top_k)
    rows = (await db.execute(stmt)).all()

    results: list[RetrievedChunk] = []
    for chunk, document_id, document_name, distance in rows:
        doc_name, doc_title, section = _resolve_document_metadata(document_name, chunk)
        similarity = max(-1.0, min(1.0, 1.0 - float(distance))) if distance is not None else 0.0
        results.append(
            RetrievedChunk(
                chunk_id=chunk.id,
                document_id=document_id,
                document_name=doc_name,
                document_title=doc_title,
                section_heading=section,
                page_number=chunk.page_number,
                chunk_index=chunk.chunk_index,
                similarity=round(similarity, 4),
                content=chunk.content,
            )
        )
    return results
