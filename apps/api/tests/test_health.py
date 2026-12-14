from types import SimpleNamespace

from sqlalchemy.exc import OperationalError

from app.db.session import get_paradedb
from app.main import app


def test_root_endpoint(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "message" in response.json()


def test_health_check(client):
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert "version" in data
    assert "app_name" in data


async def _fake_paradedb():
    yield SimpleNamespace()


def test_readiness_check(client, monkeypatch):
    async def fake_status(session):
        return {"extension": True, "index": True}

    app.dependency_overrides[get_paradedb] = _fake_paradedb
    monkeypatch.setattr("app.api.v1.health.bm25_index_status", fake_status)

    response = client.get("/api/v1/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "search": {"bm25_index": True}}


def test_readiness_reports_missing_index(client, monkeypatch):
    async def fake_status(session):
        return {"extension": True, "index": False}

    app.dependency_overrides[get_paradedb] = _fake_paradedb
    monkeypatch.setattr("app.api.v1.health.bm25_index_status", fake_status)

    response = client.get("/api/v1/ready")
    assert response.status_code == 503
    assert "index" in response.json()["detail"]


def test_readiness_reports_paradedb_unavailable(client, monkeypatch):
    async def fake_status(session):
        raise OperationalError("SELECT 1", {}, Exception("paradedb down"))

    app.dependency_overrides[get_paradedb] = _fake_paradedb
    monkeypatch.setattr("app.api.v1.health.bm25_index_status", fake_status)

    response = client.get("/api/v1/ready")
    assert response.status_code == 503
