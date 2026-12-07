import hashlib
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.v1.documents import _get_storage_client_or_503
from app.core.config import settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.document import DocumentChunk
from app.services.storage import StorageConfigurationError, SupabaseS3StorageClient


@pytest_asyncio.fixture
async def docs_db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async with session_factory() as session:
        yield session

    await engine.dispose()


def test_upload_pdf_success_and_presigned_download(docs_db_session):
    mock_s3 = MagicMock()
    mock_s3.put_object.return_value = {"ETag": '"etag-123"'}
    mock_s3.generate_presigned_url.return_value = "https://example.supabase.co/signed-pdf"

    storage = SupabaseS3StorageClient(bucket="medv-test-bucket", s3_client=mock_s3)

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage

    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF"
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()

    try:
        with patch("app.api.v1.documents._enqueue_ingestion_task", return_value="celery-task-123") as mock_enqueue:
            with TestClient(app) as client:
                resp = client.post(
                    "/api/v1/documents/upload",
                    files={"file": ("Discharge Summary (1).pdf", pdf_bytes, "application/pdf")},
                    data={"patient_id": "patient-001"},
                )
                assert resp.status_code == 201
                body = resp.json()
                assert body["bucket"] == "medv-test-bucket"
                assert body["patient_id"] == "patient-001"
                assert body["filename"] == "Discharge_Summary_1_.pdf"
                assert body["size_bytes"] == len(pdf_bytes)
                assert body["sha256"] == expected_sha
                assert body["object_key"].startswith("patients/patient-001/")
                assert body["object_key"].endswith(".pdf")
                assert body["celery_task_id"] == "celery-task-123"
                assert body["ingestion_status"] == "queued"

                mock_enqueue.assert_called_once_with(body["document_id"])
                mock_s3.put_object.assert_called_once()
                put_kwargs = mock_s3.put_object.call_args.kwargs
                assert put_kwargs["Bucket"] == "medv-test-bucket"
                assert put_kwargs["Body"] == pdf_bytes
                assert put_kwargs["ContentType"] == "application/pdf"

                status_resp = client.get(f"/api/v1/documents/{body['document_id']}?include_chunks=true")
                assert status_resp.status_code == 200
                status_body = status_resp.json()
                assert status_body["ingestion_status"] == "queued"
                assert status_body["celery_task_id"] == "celery-task-123"
                assert status_body["chunks"] == []

                dl_resp = client.get(f"/api/v1/documents/{body['document_id']}/download-url")
                assert dl_resp.status_code == 200
                dl_body = dl_resp.json()
                assert dl_body["url"] == "https://example.supabase.co/signed-pdf"
                assert dl_body["object_key"] == body["object_key"]

                missing_resp = client.get("/api/v1/documents/nonexistent-id/download-url")
                assert missing_resp.status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_upload_succeeds_as_pending_when_redis_broker_unavailable(docs_db_session):
    mock_s3 = MagicMock()
    mock_s3.put_object.return_value = {"ETag": '"etag-456"'}
    storage = SupabaseS3StorageClient(bucket="medv-test-bucket", s3_client=mock_s3)

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage

    pdf_bytes = b"%PDF-1.4\n%%EOF"

    try:
        with patch(
            "app.api.v1.documents._enqueue_ingestion_task",
            side_effect=ConnectionError("Redis unavailable"),
        ):
            with TestClient(app) as client:
                resp = client.post(
                    "/api/v1/documents/upload",
                    files={"file": ("doc.pdf", pdf_bytes, "application/pdf")},
                )
        assert resp.status_code == 201
        body = resp.json()
        assert body["ingestion_status"] == "pending"
        assert body["celery_task_id"] is None
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_get_document_status_returns_stored_chunks(docs_db_session):
    mock_s3 = MagicMock()
    mock_s3.put_object.return_value = {"ETag": '"etag-789"'}
    storage = SupabaseS3StorageClient(bucket="medv-test-bucket", s3_client=mock_s3)

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage

    try:
        with patch("app.api.v1.documents._enqueue_ingestion_task", return_value="task-99"):
            with TestClient(app) as client:
                up = client.post(
                    "/api/v1/documents/upload",
                    files={"file": ("doc.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
                    data={"patient_id": "patient-xyz"},
                )
                doc_id = up.json()["document_id"]

                docs_db_session.add(
                    DocumentChunk(
                        document_id=doc_id,
                        patient_id="patient-xyz",
                        chunk_index=0,
                        page_number=1,
                        section_heading="Assessment",
                        content="Patient has CKD stage 3.",
                        token_count=5,
                        metadata_json={"headings": ["Assessment"]},
                    )
                )
                await docs_db_session.commit()

                res = client.get(f"/api/v1/documents/{doc_id}?include_chunks=true")
                assert res.status_code == 200
                body = res.json()
                assert len(body["chunks"]) == 1
                assert body["chunks"][0]["section_heading"] == "Assessment"
                assert body["chunks"][0]["content"] == "Patient has CKD stage 3."
    finally:
        app.dependency_overrides.clear()


def test_upload_rejects_non_pdf_magic_header_and_extension(docs_db_session):
    mock_s3 = MagicMock()
    storage = SupabaseS3StorageClient(bucket="medv-test-bucket", s3_client=mock_s3)

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage

    try:
        with TestClient(app) as client:
            bad_ext = client.post(
                "/api/v1/documents/upload",
                files={"file": ("notes.txt", b"%PDF-1.4 fake", "text/plain")},
            )
            assert bad_ext.status_code == 400

            bad_magic = client.post(
                "/api/v1/documents/upload",
                files={"file": ("fake.pdf", b"not actually a pdf", "application/pdf")},
            )
            assert bad_magic.status_code == 400
            mock_s3.put_object.assert_not_called()
    finally:
        app.dependency_overrides.clear()


def test_upload_rejects_oversized_pdf_with_413(docs_db_session, monkeypatch):
    mock_s3 = MagicMock()
    storage = SupabaseS3StorageClient(bucket="medv-test-bucket", s3_client=mock_s3)

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage
    monkeypatch.setattr(settings, "PDF_MAX_UPLOAD_BYTES", 32)

    try:
        with TestClient(app) as client:
            oversized = b"%PDF-1.4\n" + b"A" * 64
            resp = client.post(
                "/api/v1/documents/upload",
                files={"file": ("big.pdf", oversized, "application/pdf")},
            )
            assert resp.status_code == 413
            mock_s3.put_object.assert_not_called()
    finally:
        app.dependency_overrides.clear()


def test_upload_missing_s3_config_returns_sanitized_503(docs_db_session, monkeypatch):
    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    monkeypatch.setattr(settings, "SUPABASE_S3_ENDPOINT_URL", None)
    monkeypatch.setattr(settings, "SUPABASE_S3_ACCESS_KEY_ID", None)
    monkeypatch.setattr(settings, "SUPABASE_S3_SECRET_ACCESS_KEY", None)

    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/documents/upload",
                files={"file": ("doc.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
            )
            assert resp.status_code == 503
            assert resp.json()["detail"] == "Document storage service is not configured."
    finally:
        app.dependency_overrides.clear()


def test_upload_s3_failure_returns_sanitized_500(docs_db_session):
    mock_s3 = MagicMock()
    mock_s3.put_object.side_effect = RuntimeError("secret-s3-access-key-leak")
    storage = SupabaseS3StorageClient(bucket="medv-test-bucket", s3_client=mock_s3)

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage

    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/documents/upload",
                files={"file": ("doc.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
            )
            assert resp.status_code == 500
            assert resp.json()["detail"] == "Failed to store PDF document in object storage."
            assert "secret-s3-access-key-leak" not in resp.text
    finally:
        app.dependency_overrides.clear()


def test_storage_client_requires_credentials_when_not_injected(monkeypatch):
    monkeypatch.setattr(settings, "SUPABASE_S3_ENDPOINT_URL", None)
    monkeypatch.setattr(settings, "SUPABASE_S3_ACCESS_KEY_ID", None)
    monkeypatch.setattr(settings, "SUPABASE_S3_SECRET_ACCESS_KEY", None)
    with pytest.raises(StorageConfigurationError):
        SupabaseS3StorageClient()


def test_upload_does_not_overwrite_status_already_updated_by_fast_worker(docs_db_session):
    from sqlalchemy import update
    from app.models.document import UploadedDocument

    mock_s3 = MagicMock()
    mock_s3.put_object.return_value = {"ETag": '"etag-fast"'}
    storage = SupabaseS3StorageClient(bucket="medv-test-bucket", s3_client=mock_s3)

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage

    async def _fast_worker_to_thread(fn, *args, **kwargs):
        if getattr(fn, "__name__", "") == "_enqueue_ingestion_task":
            doc_id = args[0]
            # Simulate a fast Celery worker finishing BEFORE the upload handler commits 'queued'
            await docs_db_session.execute(
                update(UploadedDocument)
                .where(UploadedDocument.id == doc_id)
                .values(ingestion_status="ready", chunk_count=3)
            )
            await docs_db_session.commit()
            return "fast-task-id"
        return fn(*args, **kwargs)

    try:
        with patch("app.api.v1.documents.asyncio.to_thread", side_effect=_fast_worker_to_thread):
            with TestClient(app) as client:
                resp = client.post(
                    "/api/v1/documents/upload",
                    files={"file": ("fast.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
                )
        assert resp.status_code == 201
        body = resp.json()
        assert body["celery_task_id"] == "fast-task-id"
        assert body["ingestion_status"] == "ready"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_get_document_status_exposes_celery_progress_metadata(docs_db_session):
    from app.models.document import UploadedDocument

    doc = UploadedDocument(
        patient_id="patient-001",
        original_filename="prog.pdf",
        content_type="application/pdf",
        size_bytes=256,
        sha256="proghash",
        storage_bucket="medv-test-bucket",
        object_key="uploads/prog.pdf",
        celery_task_id="task-prog-1",
        ingestion_status="processing",
    )
    docs_db_session.add(doc)
    await docs_db_session.commit()

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        with patch("app.api.v1.documents._read_celery_progress", return_value=("chunking", 80)):
            with TestClient(app) as client:
                resp = client.get(f"/api/v1/documents/{doc.id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ingestion_status"] == "processing"
        assert body["ingestion_stage"] == "chunking"
        assert body["progress_pct"] == 80
    finally:
        app.dependency_overrides.clear()
