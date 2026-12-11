from typing import List, Optional

from pydantic import BaseModel, Field, field_validator


class AskMedVigilRequest(BaseModel):
    """Query payload for cosine similarity chunk retrieval."""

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
    """Retrieved document chunk scored by cosine similarity."""

    chunk_id: str
    document_id: Optional[str] = None
    document_name: str
    document_title: Optional[str] = None
    section_heading: Optional[str] = None
    page_number: Optional[int] = None
    chunk_index: int
    similarity: float = Field(..., description="Cosine similarity score in [-1, 1].")
    content: str


class AskMedVigilResponse(BaseModel):
    """Cosine similarity search results for an Ask MedVigil query."""

    query: str
    model: str
    dimensions: int
    chunks: List[MatchedChunkOut]
