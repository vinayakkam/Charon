from __future__ import annotations

from fastapi.testclient import TestClient

from charon.api.app import create_app
from charon.db.session import create_engine


def test_health_is_always_ok() -> None:
    engine = create_engine("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none")
    client = TestClient(create_app(engine))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["service"] == "charon"


def test_ready_is_503_when_database_is_down() -> None:
    engine = create_engine("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none")
    client = TestClient(create_app(engine))
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"


def test_no_public_docs() -> None:
    engine = create_engine("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none")
    client = TestClient(create_app(engine))
    assert client.get("/docs").status_code == 404
