from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, List, Optional

_BOILERPLATE_PREFIXES = (
    "this label may not be the latest approved by fda",
    "for current labeling information",
    "highlights of prescribing information",
    "these highlights do not include all the information",
    "initial u.s. approval",
)

_FDA_TITLE_RE = re.compile(
    r"^(?P<brand>[A-Za-z][A-Za-z0-9\-\s]{1,40}?)\s*[®™]?\s*\((?P<generic>[^()]{2,60})\)"
)


@dataclass(frozen=True)
class DocumentContext:
    """Minimal document-level metadata attached to every ingested chunk."""

    drug_name: Optional[str]
    document_title: Optional[str]
    source: Optional[str]
    object_key: Optional[str] = None


def _clean_line(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u00ae", "®").replace("\u2122", "™")).strip()


def _is_boilerplate(line: str) -> bool:
    lowered = line.lower()
    return any(lowered.startswith(prefix) for prefix in _BOILERPLATE_PREFIXES)


def _iter_early_texts(dl_doc: Any, max_items: int = 15) -> List[str]:
    texts = getattr(dl_doc, "texts", None) or []
    candidates: List[str] = []
    for item in texts[:max_items]:
        raw = getattr(item, "text", None)
        if not isinstance(raw, str):
            continue
        cleaned = _clean_line(raw)
        if cleaned:
            candidates.append(cleaned)
    return candidates


def _extract_drug_from_title(title: str) -> Optional[str]:
    match = _FDA_TITLE_RE.match(title)
    if match:
        brand = _clean_line(match.group("brand"))
        generic = _clean_line(match.group("generic"))
        return f"{brand} ({generic})"
    return None


def _fallback_title_from_filename(filename: str) -> str:
    stem = os.path.splitext(os.path.basename(filename or ""))[0]
    return re.sub(r"[_\-]+", " ", stem).strip() or "Untitled Document"


def extract_document_context(
    dl_doc: Any,
    filename: Optional[str] = None,
    object_key: Optional[str] = None,
) -> DocumentContext:
    """Extract compact document-level context (drug name, title, source) from a DoclingDocument."""
    source = os.path.basename((filename or "").strip()) or None
    candidates = _iter_early_texts(dl_doc)

    document_title: Optional[str] = None
    drug_name: Optional[str] = None

    for line in candidates:
        if _is_boilerplate(line):
            continue
        if drug_name is None:
            parsed_drug = _extract_drug_from_title(line)
            if parsed_drug:
                drug_name = parsed_drug
                document_title = line[:140]
                break
        if document_title is None and len(line) >= 3:
            document_title = line[:140]

    if not document_title and source:
        doc_name = getattr(dl_doc, "name", None)
        if isinstance(doc_name, str) and doc_name.strip():
            document_title = _clean_line(doc_name)[:140]
        else:
            document_title = _fallback_title_from_filename(source)

    if drug_name is None and document_title:
        drug_name = _extract_drug_from_title(document_title)

    return DocumentContext(
        drug_name=drug_name,
        document_title=document_title,
        source=source,
        object_key=object_key,
    )
