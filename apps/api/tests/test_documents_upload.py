import hashlib
from unittest.mock import MagicMock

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

            mock_s3.put_object.assert_called_once()
            put_kwargs = mock_s3.put_object.call_args.kwargs
            assert put_kwargs["Bucket"] == "medv-test-bucket"
            assert put_kwargs["Body"] == pdf_bytes
            assert put_kwargs["ContentType"] == "application/pdf"

            dl_resp = client.get(f"/api/v1/documents/{body['document_id']}/download-url")
            assert dl_resp.status_code == 200
            dl_body = dl_resp.json()
            assert dl_body["url"] == "https://example.supabase.co/signed-pdf"
            assert dl_body["object_key"] == body["object_key"]

            missing_resp = client.get("/api/v1/documents/nonexistent-id/download-url")
            assert missing_resp.status_code == 404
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
