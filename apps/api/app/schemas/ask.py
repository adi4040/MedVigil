from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class AskMedVigilRequest(BaseModel):
    """Query payload for hybrid chunk retrieval and grounded answer generation."""

    query: str = Field(..., min_length=1, max_length=2000, description="User clinical question.")
    top_k: int = Field(default=5, ge=1, le=20, description="Maximum number of chunks to return.")

    @field_validator("query")
    @classmethod
    def _validate_query(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Query must not be blank.")
        return trimmed


class MatchedChunkOut(BaseModel):
    """Retrieved document chunk scored by hybrid RRF / cosine similarity."""

    chunk_id: str
    document_id: Optional[str] = None
    document_name: str
    document_title: Optional[str] = None
    section_heading: Optional[str] = None
    page_number: Optional[int] = None
    chunk_index: int
    similarity: float = Field(..., description="Retrieval relevance score (cosine or RRF).")
    content: str


class AskMedVigilResponse(BaseModel):
    """Hybrid search results for an Ask MedVigil query."""

    query: str
    model: str
    dimensions: int
    chunks: List[MatchedChunkOut]


AskStreamEventType = Literal["status", "retrieval", "token", "done", "error"]


class AskStreamChunk(BaseModel):
    """Single SSE payload emitted during Ask MedVigil streaming."""

    event: AskStreamEventType
    message: Optional[str] = None
    text: Optional[str] = None
    chunks: Optional[List[MatchedChunkOut]] = None
    answer: Optional[str] = None
    cited_chunk_indices: Optional[List[int]] = None
    insufficient_evidence: Optional[bool] = None
    model: Optional[str] = None
    error: Optional[str] = None
