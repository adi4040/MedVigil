from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from app.core.config import settings


@dataclass
class ParsedChunk:
    """Normalized chunk extracted from Docling's HybridChunker."""

    chunk_index: int
    content: str
    token_count: int
    page_number: Optional[int] = None
    section_heading: Optional[str] = None
    metadata_json: Optional[Dict[str, Any]] = None


def _estimate_token_count(text: str, tokenizer: Optional[Any] = None) -> int:
    if tokenizer is not None and hasattr(tokenizer, "count_tokens"):
        try:
            return int(tokenizer.count_tokens(text))
        except Exception:
            pass
    return len(text.split())


def extract_chunk_record(
    chunk: Any,
    chunk_index: int,
    contextualized_text: str,
    tokenizer: Optional[Any] = None,
) -> ParsedChunk:
    """Normalize a Docling HybridChunker output chunk into database-ready fields."""
    meta = getattr(chunk, "meta", None)
    headings = list(getattr(meta, "headings", None) or [])
    section_heading = " > ".join(str(h).strip() for h in headings if str(h).strip()) or None
    if section_heading and len(section_heading) > 512:
        section_heading = section_heading[:509] + "..."

    page_numbers: List[int] = []
    labels: List[str] = []
    doc_items = getattr(meta, "doc_items", None) or []
    for item in doc_items:
        label = getattr(item, "label", None)
        if label is not None:
            labels.append(str(label))
        for prov in getattr(item, "prov", None) or []:
            page_no = getattr(prov, "page_no", None)
            if isinstance(page_no, int) and page_no not in page_numbers:
                page_numbers.append(page_no)

    page_number = min(page_numbers) if page_numbers else None
    metadata_json: Dict[str, Any] = {
        "headings": headings,
        "page_numbers": sorted(page_numbers),
        "labels": sorted(set(labels)),
    }

    return ParsedChunk(
        chunk_index=chunk_index,
        content=contextualized_text,
        token_count=_estimate_token_count(contextualized_text, tokenizer=tokenizer),
        page_number=page_number,
        section_heading=section_heading,
        metadata_json=metadata_json,
    )


class DoclingHybridChunker:
    """Structure-aware HybridChunker wrapper preserving headings and tables."""

    def __init__(
        self,
        *,
        max_tokens: Optional[int] = None,
        tokenizer_model: Optional[str] = None,
        chunker: Optional[Any] = None,
    ):
        self.max_tokens = max_tokens or settings.CHUNK_MAX_TOKENS
        self.tokenizer_model = tokenizer_model or settings.DOCLING_TOKENIZER_MODEL
        self._chunker = chunker

    def _get_chunker(self) -> Any:
        if self._chunker is None:
            from docling.chunking import HybridChunker
            from docling_core.transforms.chunker.hierarchical_chunker import (
                ChunkingDocSerializer,
                ChunkingSerializerProvider,
            )
            from docling_core.transforms.chunker.tokenizer.huggingface import (
                HuggingFaceTokenizer,
            )
            from docling_core.transforms.serializer.markdown import (
                MarkdownTableSerializer,
            )

            class MarkdownTableSerializerProvider(ChunkingSerializerProvider):
                """Serializer provider using compact Markdown tables instead of TripletTableSerializer."""

                def get_serializer(self, doc: Any) -> ChunkingDocSerializer:
                    return ChunkingDocSerializer(
                        doc=doc,
                        table_serializer=MarkdownTableSerializer(),
                    )

            model_name = self.tokenizer_model or "sentence-transformers/all-MiniLM-L6-v2"
            tokenizer = HuggingFaceTokenizer.from_pretrained(
                model_name=model_name,
                max_tokens=self.max_tokens,
            )
            self._chunker = HybridChunker(
                tokenizer=tokenizer,
                merge_peers=True,
                serializer_provider=MarkdownTableSerializerProvider(),
            )
        return self._chunker

    def chunk(self, dl_doc: Any) -> List[ParsedChunk]:
        """Split a DoclingDocument into contextualized hybrid chunks."""
        chunker = self._get_chunker()
        tokenizer = getattr(chunker, "tokenizer", None)

        records: List[ParsedChunk] = []
        for idx, chunk in enumerate(chunker.chunk(dl_doc=dl_doc)):
            contextualized = chunker.contextualize(chunk=chunk)
            text = (contextualized or getattr(chunk, "text", "") or "").strip()
            if not text:
                continue
            records.append(
                extract_chunk_record(
                    chunk=chunk,
                    chunk_index=len(records),
                    contextualized_text=text,
                    tokenizer=tokenizer,
                )
            )
        return records
