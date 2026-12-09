import asyncio
import hashlib
from io import BytesIO
import os
from time import sleep
from unittest.mock import MagicMock, patch
from uuid import uuid4

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool, StaticPool

from app.api.v1.documents import _get_storage_client_or_503
from app.core.config import settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.document import EMBEDDING_DIMENSIONS, DocumentChunk, DocumentContent, UploadedDocument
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


def _mock_storage():
    objects = {}
    mock_s3 = MagicMock()

    def lookup(bucket, key, operation):
        try:
            return objects[bucket, key]
        except KeyError:
            raise ClientError({"Error": {"Code": "404"}}, operation) from None

    def put_object(*, Bucket, Key, Body, Metadata, **_):
        objects[Bucket, Key] = (Body, Metadata)

    def head_object(*, Bucket, Key):
        data, metadata = lookup(Bucket, Key, "HeadObject")
        return {"ContentLength": len(data), "Metadata": metadata}

    def get_object(*, Bucket, Key):
        data, _ = lookup(Bucket, Key, "GetObject")
        return {"Body": BytesIO(data)}

    mock_s3.put_object.side_effect = put_object
    mock_s3.head_object.side_effect = head_object
    mock_s3.get_object.side_effect = get_object
    return SupabaseS3StorageClient(bucket="medv-test-bucket", s3_client=mock_s3), mock_s3


def test_upload_pdf_success_and_download(docs_db_session):
    storage, mock_s3 = _mock_storage()

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage

    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF"
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()

    try:
        with patch("app.api.v1.documents.publish_ingestion_job") as mock_enqueue:
            with TestClient(app) as client:
                resp = client.post(
                    "/api/v1/documents/upload",
                    files={"file": ("Discharge Summary (1).pdf", pdf_bytes, "application/pdf")},
                    data={"patient_id": "patient-001"},
                )
                assert resp.status_code == 201
                body = resp.json()
                assert body["reused_content"] is False
                assert "object_key" not in body
                assert body["patient_id"] == "patient-001"
                assert body["filename"] == "Discharge_Summary_1_.pdf"
                assert body["size_bytes"] == len(pdf_bytes)
                assert body["sha256"] == expected_sha
                assert body["celery_task_id"] == mock_enqueue.call_args.args[1]
                assert body["ingestion_status"] == "queued"

                mock_enqueue.assert_called_once()
                assert mock_enqueue.call_args.args[0] != body["document_id"]
                mock_s3.put_object.assert_called_once()
                put_kwargs = mock_s3.put_object.call_args.kwargs
                assert put_kwargs["Bucket"] == "medv-test-bucket"
                assert put_kwargs["Key"] == f"documents/by-sha256/{expected_sha}.pdf"
                assert put_kwargs["Body"] == pdf_bytes
                assert put_kwargs["ContentType"] == "application/pdf"

                status_resp = client.get(f"/api/v1/documents/{body['document_id']}?include_chunks=true")
                assert status_resp.status_code == 200
                status_body = status_resp.json()
                assert status_body["ingestion_status"] == "queued"
                assert status_body["celery_task_id"] == body["celery_task_id"]
                assert status_body["chunks"] == []

                dl_resp = client.get(f"/api/v1/documents/{body['document_id']}/download-url")
                assert dl_resp.status_code == 200
                dl_body = dl_resp.json()
                assert dl_body["url"] == f"/api/v1/documents/{body['document_id']}/download"
                pdf = client.get(dl_body["url"])
                assert pdf.content == pdf_bytes
                assert pdf.headers["content-disposition"] == 'attachment; filename="Discharge_Summary_1_.pdf"'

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
            "app.api.v1.documents.publish_ingestion_job",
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


def test_reuses_a_stored_object_even_without_a_committed_upload(docs_db_session):
    storage, mock_s3 = _mock_storage()
    pdf = b"%PDF-1.4\nUncommitted upload\n%%EOF"
    key = f"documents/by-sha256/{hashlib.sha256(pdf).hexdigest()}.pdf"
    mock_s3.put_object(Bucket=storage.bucket, Key=key, Body=pdf, Metadata={})
    mock_s3.put_object.reset_mock()

    async def override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage
    try:
        with patch("app.api.v1.documents.publish_ingestion_job") as publish, TestClient(app) as client:
            response = client.post(
                "/api/v1/documents/upload", files={"file": ("restored.pdf", pdf, "application/pdf")},
            )
        assert response.status_code == 201
        assert response.json()["reused_content"] is True
        mock_s3.get_object.assert_called_once_with(Bucket=storage.bucket, Key=key)
        mock_s3.put_object.assert_not_called()
        publish.assert_called_once()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_processed_duplicate_reuses_the_same_stored_pdf_chunks_and_vectors(docs_db_session):
    storage, mock_s3 = _mock_storage()
    pdf = b"%PDF-1.4\n%%EOF"

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage

    try:
        with patch("app.api.v1.documents.publish_ingestion_job") as publish:
            with TestClient(app) as client:
                up = client.post(
                    "/api/v1/documents/upload",
                    files={"file": ("original.pdf", pdf, "application/pdf")},
                    data={"patient_id": "patient-xyz"},
                )
                doc_id = up.json()["document_id"]
                doc = await docs_db_session.get(UploadedDocument, doc_id)
                content = await docs_db_session.get(DocumentContent, doc.content_id)
                content.ingestion_status = content.embedding_status = "ready"
                content.chunk_count = 1

                docs_db_session.add(
                    DocumentChunk(
                        content_id=content.id,
                        chunk_index=0,
                        page_number=1,
                        section_heading="Assessment",
                        content="[Section: Assessment | Source: original.pdf]\n\nSynthetic assessment.",
                        token_count=5,
                        metadata_json={"headings": ["Assessment"], "source": "original.pdf"},
                        embedding=[0.125] * EMBEDDING_DIMENSIONS,
                    )
                )
                await docs_db_session.commit()

                duplicate = client.post(
                    "/api/v1/documents/upload",
                    files={"file": ("renamed.pdf", pdf, "application/pdf")},
                    data={"patient_id": "patient-abc"},
                )
                assert duplicate.status_code == 201, duplicate.text
                alias = duplicate.json()
                assert alias["document_id"] != doc_id
                assert alias["patient_id"] == "patient-abc"
                assert alias["reused_content"] is True
                assert alias["ingestion_status"] == "ready"
                publish.assert_called_once()
                mock_s3.put_object.assert_called_once()

                res = client.get(f"/api/v1/documents/{alias['document_id']}?include_chunks=true")
                assert res.status_code == 200
                body = res.json()
                assert body["embedding"]["status"] == "ready"
                assert body["embedding"]["embedded_chunks"] == 1
                assert len(body["chunks"]) == 1
                chunk = body["chunks"][0]
                assert chunk["section_heading"] == "Assessment"
                assert chunk["metadata_json"]["source"] == "renamed.pdf"
                assert "original.pdf" not in chunk["content"]
                original = client.get(f"/api/v1/documents/{doc_id}?include_chunks=true").json()
                assert original["chunks"][0]["id"] == chunk["id"]
                assert await docs_db_session.scalar(select(func.count()).select_from(DocumentChunk)) == 1

                await docs_db_session.delete(doc)
                await docs_db_session.commit()
                download = client.get(f"/api/v1/documents/{alias['document_id']}/download")
                assert download.content == pdf
                assert download.headers["content-disposition"] == 'attachment; filename="renamed.pdf"'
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
    mock_s3 = MagicMock()
    mock_s3.put_object.return_value = {"ETag": '"etag-fast"'}
    storage = SupabaseS3StorageClient(bucket="medv-test-bucket", s3_client=mock_s3)

    async def _override_db():
        yield docs_db_session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage

    async def _fast_worker_to_thread(fn, *args, **kwargs):
        if getattr(fn, "__name__", "") == "publish_ingestion_job":
            content_id = args[0]
            await docs_db_session.execute(
                update(DocumentContent)
                .where(DocumentContent.id == content_id)
                .values(ingestion_status="ready", chunk_count=3)
            )
            await docs_db_session.commit()
            return None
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
        assert body["celery_task_id"]
        assert body["ingestion_status"] == "ready"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_get_document_status_exposes_celery_progress_metadata(docs_db_session):
    doc = UploadedDocument(
        patient_id="patient-001",
        original_filename="prog.pdf",
        content=DocumentContent(
            size_bytes=256, sha256="proghash", storage_bucket="medv-test-bucket", object_key="uploads/prog.pdf",
            celery_task_id="task-prog-1", ingestion_status="processing",
        ),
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


@pytest.mark.asyncio
async def test_concurrent_uploads_share_one_storage_write_and_ingestion(tmp_path):
    storage, mock_s3 = _mock_storage()
    put = mock_s3.put_object.side_effect

    def slow_put(**kwargs):
        sleep(0.15)
        put(**kwargs)

    mock_s3.put_object.side_effect = slow_put
    path = (tmp_path / "concurrent.db").as_posix()
    postgres = os.getenv("EMBEDDING_TEST_DATABASE_URL")
    if postgres:
        engine = create_async_engine(postgres.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool)
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    pdf = f"%PDF-1.4\n{uuid4()}\n%%EOF".encode()
    digest = hashlib.sha256(pdf).hexdigest()

    async def override_db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[_get_storage_client_or_503] = lambda: storage
    try:
        with patch("app.api.v1.documents.publish_ingestion_job") as publish:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                requests = [
                    client.post("/api/v1/documents/upload", files={"file": (name, pdf, "application/pdf")})
                    for name in ("one.pdf", "two.pdf")
                ]
                responses = await asyncio.gather(*requests)
        assert [response.status_code for response in responses] == [201, 201], [r.text for r in responses]
        one, two = [response.json() for response in responses]
        assert one["document_id"] != two["document_id"]
        assert one["celery_task_id"] == two["celery_task_id"]
        assert one["reused_content"] != two["reused_content"]
        mock_s3.put_object.assert_called_once()
        publish.assert_called_once()
        async with sessions() as session:
            count = await session.scalar(select(func.count()).select_from(DocumentContent).where(DocumentContent.sha256 == digest))
            assert count == 1
    finally:
        app.dependency_overrides.clear()
        if postgres:
            async with sessions.begin() as session:
                match = select(DocumentContent.id).where(DocumentContent.sha256 == digest)
                await session.execute(delete(UploadedDocument).where(UploadedDocument.content_id.in_(match)))
                await session.execute(delete(DocumentContent).where(DocumentContent.sha256 == digest))
        await engine.dispose()
