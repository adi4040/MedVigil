
import argparse
import time
from pathlib import Path

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import (
    PdfPipelineOptions,
    TableFormerMode,
    TableStructureOptions,
)
from docling.document_converter import (
    DocumentConverter,
    PdfFormatOption,
)


def create_converter(
    do_cell_matching: bool,
    mode: TableFormerMode = TableFormerMode.ACCURATE,
):
    """
    Create a Docling converter with a specific
    cell-matching and TableFormer mode configuration.
    """

    pipeline_options = PdfPipelineOptions(
        do_table_structure=True
    )

    pipeline_options.table_structure_options = (
        TableStructureOptions(
            mode=mode,
            do_cell_matching=do_cell_matching,
        )
    )

    return DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(
                pipeline_options=pipeline_options
            )
        }
    )


def export_tables(doc, output_dir: Path):
    """
    Export every detected table into Markdown and HTML.
    Also save the complete parsed document.
    """

    tables_dir = output_dir / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)

    print(f"\nTotal tables detected: {len(doc.tables)}")

    # Save complete document representations.
    doc.save_as_markdown(
        output_dir / "complete_document.md"
    )

    doc.save_as_json(
        output_dir / "complete_document.json"
    )

    for index, table in enumerate(doc.tables, start=1):

        print(f"\n{'=' * 60}")
        print(f"TABLE {index}")
        print(f"{'=' * 60}")

        # Export raw table as Markdown.
        markdown = table.export_to_markdown(doc=doc)

        markdown_path = (
            tables_dir / f"table_{index}.md"
        )

        markdown_path.write_text(
            markdown,
            encoding="utf-8"
        )

        print("\n--- MARKDOWN ---")
        print(markdown)

        # Export raw table as HTML.
        html = table.export_to_html(doc=doc)

        html_path = (
            tables_dir / f"table_{index}.html"
        )

        html_path.write_text(
            html,
            encoding="utf-8"
        )

        print(f"\nSaved: {markdown_path}")
        print(f"Saved: {html_path}")

    print("\nDocument exports completed.")


def run_experiment(
    pdf_path: Path,
    output_root: Path,
    do_cell_matching: bool,
    mode: TableFormerMode = TableFormerMode.ACCURATE,
    experiment_name: str | None = None,
):
    """
    Parse the same PDF using one cell-matching and TableFormer mode setting.
    """

    experiment_name = experiment_name or (
        f"matching_{str(do_cell_matching).lower()}"
    )

    output_dir = output_root / experiment_name
    output_dir.mkdir(parents=True, exist_ok=True)

    print("\n" + "#" * 65)
    print(f"EXPERIMENT: {experiment_name}")
    print(f"Cell matching: {do_cell_matching} | TableFormer mode: {mode.name}")
    print("#" * 65)

    converter = create_converter(do_cell_matching, mode=mode)

    start_time = time.perf_counter()

    result = converter.convert(str(pdf_path))

    elapsed_time = time.perf_counter() - start_time

    doc = result.document

    print(f"\nProcessing time: {elapsed_time:.2f} seconds")
    print(f"Conversion status: {result.status}")

    export_tables(doc, output_dir)

    # Save processing information.
    report = (
        f"PDF: {pdf_path.name}\n"
        f"Cell matching: {do_cell_matching}\n"
        f"TableFormer mode: {mode.name}\n"
        f"Processing time: {elapsed_time:.2f} seconds\n"
        f"Tables detected: {len(doc.tables)}\n"
        f"Conversion status: {result.status}\n"
    )

    (output_dir / "report.txt").write_text(
        report,
        encoding="utf-8"
    )

    print(f"\nExperiment output: {output_dir}")

    return elapsed_time, len(doc.tables)


def main():

    parser = argparse.ArgumentParser(
        description="Compare Docling table extraction settings."
    )

    parser.add_argument(
        "--pdf",
        required=True,
        help="Path to the PDF file."
    )

    parser.add_argument(
        "--output",
        default="experiments/docling_table_analysis/output",
        help="Directory for experiment outputs."
    )

    parser.add_argument(
        "--fast-true-only",
        action="store_true",
        help="Run only TableFormerMode.FAST with do_cell_matching=True into matching_true_fast/."
    )

    args = parser.parse_args()

    pdf_path = Path(args.pdf).resolve()
    output_root = Path(args.output).resolve()

    if not pdf_path.exists():
        raise FileNotFoundError(
            f"PDF not found: {pdf_path}"
        )

    output_root.mkdir(parents=True, exist_ok=True)

    print(f"Input PDF: {pdf_path}")

    if args.fast_true_only:
        time_fast, tables_fast = run_experiment(
            pdf_path=pdf_path,
            output_root=output_root,
            do_cell_matching=True,
            mode=TableFormerMode.FAST,
            experiment_name="matching_true_fast",
        )
        print(
            f"\nFAST + Matching TRUE | Time: {time_fast:.2f}s | Tables: {tables_fast}"
        )
        return

    # Experiment A: Cell matching enabled.
    time_true, tables_true = run_experiment(
        pdf_path=pdf_path,
        output_root=output_root,
        do_cell_matching=True,
    )

    # Experiment B: Cell matching disabled.
    time_false, tables_false = run_experiment(
        pdf_path=pdf_path,
        output_root=output_root,
        do_cell_matching=False,
    )

    # Final comparison.
    print("\n" + "=" * 65)
    print("EXPERIMENT COMPARISON")
    print("=" * 65)

    print(
        f"Matching TRUE  | "
        f"Time: {time_true:.2f}s | "
        f"Tables: {tables_true}"
    )

    print(
        f"Matching FALSE | "
        f"Time: {time_false:.2f}s | "
        f"Tables: {tables_false}"
    )

    print("\nCompare the exported table Markdown and HTML files.")
    print("Do not select a configuration based on speed alone.")


if __name__ == "__main__":
    main()
