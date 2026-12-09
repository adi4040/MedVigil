from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.document import EMBEDDING_DIMENSIONS, DocumentChunk, DocumentContent
from app.services.ingestion.chunker import DoclingHybridChunker, extract_chunk_record
from app.services.ingestion.pipeline import ingest_content_sync
from app.services.storage import SupabaseS3StorageClient


@pytest.fixture
def sync_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    with SessionLocal() as session:
        yield session
    engine.dispose()


def test_extract_chunk_record_and_hybrid_chunker_wrapper():
    fake_chunk = SimpleNamespace(
        text="Raw chunk",
        meta=SimpleNamespace(
            headings=["Medications", "Discharge Plan"],
            doc_items=[
                SimpleNamespace(
                    label="text",
                    prov=[SimpleNamespace(page_no=2)],
                )
            ],
        ),
    )

    class _FakeHybridChunker:
        tokenizer = None

        def chunk(self, dl_doc):
            return [fake_chunk]

        def contextualize(self, chunk):
            return "Medications > Discharge Plan\nGabapentin 300 mg PO TID."

    wrapper = DoclingHybridChunker(chunker=_FakeHybridChunker())
    chunks = wrapper.chunk(dl_doc=object())

    assert len(chunks) == 1
    c = chunks[0]
    assert c.chunk_index == 0
    assert c.page_number == 2
    assert c.section_heading == "Medications > Discharge Plan"
    assert c.content == "Medications > Discharge Plan\nGabapentin 300 mg PO TID."
    assert c.token_count == 9
    assert c.metadata_json == {
        "headings": ["Medications", "Discharge Plan"],
        "page_numbers": [2],
        "labels": ["text"],
    }


def test_ingest_content_sync_parses_chunks_once_for_repeated_deliveries(sync_session):
    doc1 = DocumentContent(
        content_type="application/pdf",
        size_bytes=512,
        sha256="abc123",
        storage_bucket="medv-test",
        object_key="patients/patient-001/2026/12/1_note.pdf",
        ingestion_status="queued",
    )
    sync_session.add(doc1)
    sync_session.commit()

    def _fake_download(bucket, key, dest_path):
        with open(dest_path, "wb") as f:
            f.write(b"%PDF-1.4\n%%EOF")

    mock_s3 = MagicMock()
    mock_s3.download_file.side_effect = _fake_download
    storage = SupabaseS3StorageClient(bucket="medv-test", s3_client=mock_s3)

    fake_parser = MagicMock()
    fake_parser.parse.return_value = (object(), 3)

    fake_chunker = MagicMock()
    fake_chunker.chunk.return_value = [
        extract_chunk_record(
            chunk=SimpleNamespace(meta=SimpleNamespace(headings=["History"], doc_items=[])),
            chunk_index=0,
            contextualized_text="Patient has Stage 3 CKD.",
        ),
        extract_chunk_record(
            chunk=SimpleNamespace(meta=SimpleNamespace(headings=["Labs"], doc_items=[])),
            chunk_index=1,
            contextualized_text="SCr 1.9 mg/dL.",
        ),
    ]

    progress_events = []
    summary1 = ingest_content_sync(
        content_id=doc1.id,
        session=sync_session,
        storage=storage,
        parser=fake_parser,
        chunker=fake_chunker,
        on_progress=lambda stage, pct: progress_events.append((stage, pct)),
    )
    assert progress_events == [
        ("downloading", 25),
        ("parsing", 50),
        ("chunking", 80),
        ("storing", 92),
        ("ready", 100),
    ]
    assert summary1["ingestion_status"] == "ready"
    assert summary1["page_count"] == 3
    assert summary1["chunk_count"] == 2
    assert doc1.embedding_status == "queued"

    stored_chunks = sync_session.execute(
        select(DocumentChunk).where(DocumentChunk.content_id == doc1.id).order_by(DocumentChunk.chunk_index)
    ).scalars().all()
    assert len(stored_chunks) == 2
    assert stored_chunks[0].section_heading == "History"

    summary2 = ingest_content_sync(
        content_id=doc1.id,
        session=sync_session,
        storage=storage,
        parser=fake_parser,
        chunker=fake_chunker,
    )
    assert summary2["chunk_count"] == 2
    assert summary2["embedding_job_id"] == summary1["embedding_job_id"]
    assert fake_parser.parse.call_count == 1
    mock_s3.download_file.assert_called_once()


def test_ingest_content_sync_marks_failed_on_parser_error(sync_session):
    doc = DocumentContent(
        content_type="application/pdf",
        size_bytes=128,
        sha256="badhash",
        storage_bucket="medv-test",
        object_key="uploads/2026/12/bad.pdf",
        ingestion_status="queued",
    )
    sync_session.add(doc)
    sync_session.commit()

    def _fake_download(bucket, key, dest_path):
        with open(dest_path, "wb") as f:
            f.write(b"%PDF-1.4\n%%EOF")

    mock_s3 = MagicMock()
    mock_s3.download_file.side_effect = _fake_download
    storage = SupabaseS3StorageClient(bucket="medv-test", s3_client=mock_s3)

    failing_parser = MagicMock()
    failing_parser.parse.side_effect = RuntimeError("internal secret path failure")

    with pytest.raises(RuntimeError):
        ingest_content_sync(
            content_id=doc.id,
            session=sync_session,
            storage=storage,
            parser=failing_parser,
        )

    refreshed = sync_session.get(DocumentContent, doc.id)
    assert refreshed is not None
    assert refreshed.ingestion_status == "failed"
    assert refreshed.error_message == "Document parsing failed during background ingestion."


def test_supabase_sync_and_async_database_url_formatting():
    from app.core.config import Settings

    s = Settings(DATABASE_URL="postgresql://user:pass@db.example.supabase.co:5432/postgres")
    assert s.get_async_database_url() == "postgresql+asyncpg://user:pass@db.example.supabase.co:5432/postgres"
    assert s.get_sync_database_url() == "postgresql://user:pass@db.example.supabase.co:5432/postgres"


def test_celery_task_runs_in_eager_mode(sync_session):
    from unittest.mock import patch
    from app.workers.tasks import ingest_document_content

    doc = DocumentContent(
        content_type="application/pdf",
        size_bytes=64,
        sha256="eagerhash",
        storage_bucket="medv-test",
        object_key="patients/patient-001/2026/12/eager.pdf",
        ingestion_status="queued",
        celery_task_id="eager-task",
    )
    sync_session.add(doc)
    sync_session.commit()

    def _fake_download(bucket, key, dest_path):
        with open(dest_path, "wb") as f:
            f.write(b"%PDF-1.4\n%%EOF")

    mock_s3 = MagicMock()
    mock_s3.download_file.side_effect = _fake_download
    storage = SupabaseS3StorageClient(bucket="medv-test", s3_client=mock_s3)

    class _SessionCtx:
        def __enter__(self):
            return sync_session

        def __exit__(self, *args):
            return False

    def dispatch_after_commit(_factory, document_id, job_id):
        assert not sync_session.in_transaction()
        assert (document_id, job_id) == (doc.id, doc.embedding_job_id)

    with (
        patch("app.workers.tasks.get_sync_session_factory", return_value=lambda: _SessionCtx()),
        patch("app.workers.tasks.get_supabase_s3_client", return_value=storage),
        patch("app.workers.tasks.dispatch_embedding_job", side_effect=dispatch_after_commit) as dispatch,
        patch("app.services.ingestion.pipeline.DoclingPdfParser.parse", return_value=(object(), 1)),
        patch(
            "app.services.ingestion.pipeline.DoclingHybridChunker.chunk",
            return_value=[
                extract_chunk_record(
                    chunk=SimpleNamespace(meta=SimpleNamespace(headings=["Plan"], doc_items=[])),
                    chunk_index=0,
                    contextualized_text="Continue current regimen.",
                )
            ],
        ),
    ):
        res = ingest_document_content.apply(args=[doc.id], task_id=doc.celery_task_id, throw=True)
        out = res.get()

    assert out["ingestion_status"] == "ready"
    assert out["chunk_count"] == 1
    dispatch.assert_called_once()
    assert sync_session.get(DocumentContent, doc.id).ingestion_status == "ready"


def test_chunker_forwards_max_tokens_to_huggingface_tokenizer():
    from unittest.mock import patch
    from docling_core.transforms.chunker.hierarchical_chunker import ChunkingSerializerProvider
    from docling_core.transforms.serializer.markdown import MarkdownTableSerializer
    from docling_core.types.doc import DoclingDocument

    fake_tok = object()
    fake_hybrid = object()

    with (
        patch(
            "docling_core.transforms.chunker.tokenizer.huggingface.HuggingFaceTokenizer.from_pretrained",
            return_value=fake_tok,
        ) as mock_from_pretrained,
        patch("docling.chunking.HybridChunker", return_value=fake_hybrid) as mock_hybrid_cls,
    ):
        wrapper = DoclingHybridChunker()
        chunker = wrapper._get_chunker()

    assert chunker is fake_hybrid
    mock_from_pretrained.assert_called_once_with(
        model_name="sentence-transformers/all-MiniLM-L6-v2",
        max_tokens=480,
    )
    assert mock_hybrid_cls.call_count == 1
    call_kwargs = mock_hybrid_cls.call_args.kwargs
    assert call_kwargs["tokenizer"] is fake_tok
    assert call_kwargs["merge_peers"] is True
    provider = call_kwargs["serializer_provider"]
    assert isinstance(provider, ChunkingSerializerProvider)
    serializer = provider.get_serializer(DoclingDocument(name="test"))
    assert isinstance(serializer.table_serializer, MarkdownTableSerializer)


def test_parser_configures_tableformer_fast_and_disables_ocr():
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import TableFormerMode
    from app.services.ingestion.parser import DoclingPdfParser

    converter = DoclingPdfParser()._get_converter()
    pdf_opts = converter.format_to_options[InputFormat.PDF].pipeline_options
    assert pdf_opts.do_ocr is False
    assert pdf_opts.do_table_structure is True
    assert pdf_opts.table_structure_options.mode == TableFormerMode.FAST


def test_worker_marks_failed_on_storage_configuration_error(sync_session):
    from unittest.mock import patch
    from app.services.storage import StorageConfigurationError
    from app.workers.tasks import ingest_document_content

    doc = DocumentContent(
        content_type="application/pdf",
        size_bytes=64,
        sha256="setupfailhash",
        storage_bucket="medv-test",
        object_key="uploads/2026/12/setup-fail.pdf",
        ingestion_status="queued",
        celery_task_id="setup-fail-task",
    )
    sync_session.add(doc)
    sync_session.commit()

    class _SessionCtx:
        def __enter__(self):
            return sync_session

        def __exit__(self, *args):
            return False

    with (
        patch("app.workers.tasks.get_sync_session_factory", return_value=lambda: _SessionCtx()),
        patch(
            "app.workers.tasks.get_supabase_s3_client",
            side_effect=StorageConfigurationError("Missing S3 credentials"),
        ),
    ):
        with pytest.raises(StorageConfigurationError):
            ingest_document_content.apply(args=[doc.id], task_id=doc.celery_task_id, throw=True)

    refreshed = sync_session.get(DocumentContent, doc.id, populate_existing=True)
    assert refreshed is not None
    assert refreshed.ingestion_status == "failed"
    assert refreshed.error_message == "Worker storage configuration error."


def test_worker_marks_failed_after_exhausted_retries(sync_session):
    from unittest.mock import patch
    from app.workers.tasks import ingest_document_content

    doc = DocumentContent(
        content_type="application/pdf",
        size_bytes=64,
        sha256="exhaustedhash",
        storage_bucket="medv-test",
        object_key="uploads/2026/12/exhausted.pdf",
        ingestion_status="queued",
        celery_task_id="exhausted-task",
    )
    sync_session.add(doc)
    sync_session.commit()

    class _SessionCtx:
        def __enter__(self):
            return sync_session

        def __exit__(self, *args):
            return False

    mock_storage = MagicMock()

    with (
        patch("app.workers.tasks.get_sync_session_factory", return_value=lambda: _SessionCtx()),
        patch("app.workers.tasks.get_supabase_s3_client", return_value=mock_storage),
        patch(
            "app.workers.tasks.ingest_content_sync",
            side_effect=RuntimeError("Persistent parse error"),
        ),
        patch.object(ingest_document_content, "max_retries", 0),
    ):
        with pytest.raises(RuntimeError, match="Persistent parse error"):
            ingest_document_content.apply(args=[doc.id], task_id=doc.celery_task_id, throw=True)

    refreshed = sync_session.get(DocumentContent, doc.id, populate_existing=True)
    assert refreshed is not None
    assert refreshed.ingestion_status == "failed"
    assert refreshed.error_message == "Document parsing failed after maximum background retries."


def test_extract_document_context_parses_fda_label_and_skips_boilerplate():
    from types import SimpleNamespace
    from app.services.ingestion.metadata import extract_document_context

    fake_doc = SimpleNamespace(
        name="neurontin_label",
        texts=[
            SimpleNamespace(text="This label may not be the latest approved by FDA."),
            SimpleNamespace(text="HIGHLIGHTS OF PRESCRIBING INFORMATION"),
            SimpleNamespace(text="NEURONTIN ® (gabapentin) capsules, for oral use"),
            SimpleNamespace(text="INDICATIONS AND USAGE"),
        ],
    )

    ctx = extract_document_context(
        dl_doc=fake_doc,
        filename="uploads/neurontin_label.pdf",
        object_key="uploads/2026/12/neurontin_label.pdf",
    )

    assert ctx.drug_name == "NEURONTIN (gabapentin)"
    assert ctx.document_title == "NEURONTIN ® (gabapentin) capsules, for oral use"
    assert ctx.source == "neurontin_label.pdf"
    assert ctx.object_key == "uploads/2026/12/neurontin_label.pdf"


def test_extract_document_context_falls_back_to_filename():
    from types import SimpleNamespace
    from app.services.ingestion.metadata import extract_document_context

    fake_doc = SimpleNamespace(name="", texts=[])
    ctx = extract_document_context(dl_doc=fake_doc, filename="patient_lab_summary.pdf")

    assert ctx.drug_name is None
    assert ctx.document_title == "patient lab summary"
    assert ctx.source == "patient_lab_summary.pdf"


def test_chunker_prepends_document_context_and_populates_metadata():
    from types import SimpleNamespace
    from app.services.ingestion.metadata import DocumentContext

    fake_meta = SimpleNamespace(
        headings=["2.3 Dosage in Renal Impairment"],
        doc_items=[SimpleNamespace(label="table", prov=[SimpleNamespace(page_no=5)])],
    )
    fake_chunk = SimpleNamespace(text="Creatinine clearance dosage table", meta=fake_meta)

    fake_inner_chunker = MagicMock()
    fake_inner_chunker.tokenizer = None
    fake_inner_chunker.chunk.return_value = [fake_chunk]
    fake_inner_chunker.contextualize.return_value = "Creatinine clearance dosage table"

    wrapper = DoclingHybridChunker()
    wrapper._chunker = fake_inner_chunker

    doc_ctx = DocumentContext(
        drug_name="NEURONTIN (gabapentin)",
        document_title="NEURONTIN ® (gabapentin) capsules, for oral use",
        source="neurontin_label.pdf",
    )

    records = wrapper.chunk(dl_doc=object(), doc_context=doc_ctx)

    assert len(records) == 1
    rec = records[0]
    expected_prefix = (
        "[Drug: NEURONTIN (gabapentin) | "
        "Title: NEURONTIN ® (gabapentin) capsules, for oral use | "
        "Section: 2.3 Dosage in Renal Impairment | "
        "Source: neurontin_label.pdf]"
    )
    assert rec.content == f"{expected_prefix}\n\nCreatinine clearance dosage table"
    assert rec.metadata_json["drug_name"] == "NEURONTIN (gabapentin)"
    assert rec.metadata_json["document_title"] == "NEURONTIN ® (gabapentin) capsules, for oral use"
    assert rec.metadata_json["section"] == "2.3 Dosage in Renal Impairment"
    assert rec.metadata_json["source"] == "neurontin_label.pdf"
    assert rec.token_count >= 10


def test_shared_chunk_context_does_not_include_upload_filename(sync_session):
    from types import SimpleNamespace
    from app.models.document import DocumentChunk

    doc = DocumentContent(
        content_type="application/pdf",
        size_bytes=128,
        sha256="ctxhash123",
        storage_bucket="medv-test",
        object_key="uploads/2026/12/neurontin_label.pdf",
        ingestion_status="queued",
    )
    sync_session.add(doc)
    sync_session.commit()

    fake_dl_doc = SimpleNamespace(
        name="neurontin_label",
        texts=[SimpleNamespace(text="NEURONTIN (gabapentin) capsules, for oral use")],
    )
    fake_parser = MagicMock()
    fake_parser.parse.return_value = (fake_dl_doc, 10)

    fake_chunk = SimpleNamespace(
        text="Hemodialysis patients should receive supplemental doses.",
        meta=SimpleNamespace(
            headings=["2.3 Dosage in Renal Impairment"],
            doc_items=[SimpleNamespace(label="text", prov=[SimpleNamespace(page_no=4)])],
        ),
    )
    fake_inner_chunker = MagicMock()
    fake_inner_chunker.tokenizer = None
    fake_inner_chunker.chunk.return_value = [fake_chunk]
    fake_inner_chunker.contextualize.return_value = (
        "Hemodialysis patients should receive supplemental doses."
    )

    chunker = DoclingHybridChunker()
    chunker._chunker = fake_inner_chunker

    def _fake_download(bucket, key, dest_path):
        with open(dest_path, "wb") as f:
            f.write(b"%PDF-1.4\n%%EOF")

    mock_s3 = MagicMock()
    mock_s3.download_file.side_effect = _fake_download
    storage = SupabaseS3StorageClient(bucket="medv-test", s3_client=mock_s3)

    out = ingest_content_sync(
        content_id=doc.id,
        session=sync_session,
        storage=storage,
        parser=fake_parser,
        chunker=chunker,
    )

    assert out["ingestion_status"] == "ready"
    assert out["chunk_count"] == 1

    stored = (
        sync_session.query(DocumentChunk)
        .filter(DocumentChunk.content_id == doc.id)
        .one()
    )
    assert stored.content.startswith("[Drug: NEURONTIN (gabapentin) |")
    assert "Hemodialysis patients should receive supplemental doses." in stored.content
    assert stored.metadata_json["drug_name"] == "NEURONTIN (gabapentin)"
    assert stored.metadata_json["section"] == "2.3 Dosage in Renal Impairment"
    assert stored.metadata_json["source"] is None
    assert "Source:" not in stored.content


def test_ready_content_replay_keeps_original_chunk_and_vector(sync_session):
    content = DocumentContent(
        size_bytes=512, sha256="reusehash123", storage_bucket="medv-test", object_key="original.pdf",
        ingestion_status="ready", embedding_status="ready", page_count=2, chunk_count=1,
    )
    chunk = DocumentChunk(
        document_content=content, chunk_index=0, content="Renal dosing chunk", embedding=[0.125] * EMBEDDING_DIMENSIONS,
    )
    sync_session.add(chunk)
    sync_session.commit()

    storage, parser = MagicMock(), MagicMock()
    summary = ingest_content_sync(content.id, sync_session, storage, parser=parser)

    storage.download_to_file_sync.assert_not_called()
    parser.parse.assert_not_called()
    assert summary["embedding_job_id"] is None
    saved = sync_session.execute(select(DocumentChunk.id, DocumentChunk.embedding)).one()
    assert saved.id == chunk.id
    assert list(saved.embedding) == [0.125] * EMBEDDING_DIMENSIONS
