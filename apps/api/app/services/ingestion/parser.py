from pathlib import Path
from typing import Any, Optional, Tuple


class DoclingPdfParser:
    """Lazy wrapper around Docling's DocumentConverter for PDF parsing."""

    def __init__(self, converter: Optional[Any] = None):
        self._converter = converter

    def _get_converter(self) -> Any:
        if self._converter is None:
            from docling.datamodel.base_models import InputFormat
            from docling.datamodel.pipeline_options import (
                PdfPipelineOptions,
                TableFormerMode,
                TableStructureOptions,
            )
            from docling.document_converter import DocumentConverter, PdfFormatOption

            pipeline_options = PdfPipelineOptions(
                do_ocr=False,
                do_table_structure=True,
                table_structure_options=TableStructureOptions(
                    mode=TableFormerMode.FAST
                ),
            )

            self._converter = DocumentConverter(
                format_options={
                    InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)
                }
            )
        return self._converter

    def parse(self, pdf_path: str | Path) -> Tuple[Any, Optional[int]]:
        """Convert a local PDF file into a DoclingDocument and extract page count."""
        converter = self._get_converter()
        result = converter.convert(str(pdf_path))
        dl_doc = result.document

        pages = getattr(dl_doc, "pages", None)
        page_count: Optional[int] = len(pages) if pages is not None else None
        return dl_doc, page_count
