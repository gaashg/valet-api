from fastapi.testclient import TestClient

from app.main import app


def test_health() -> None:
    response = TestClient(app).get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_openapi_is_served_under_api() -> None:
    """parking-web generates its API types from this document."""
    response = TestClient(app).get("/api/openapi.json")
    assert response.status_code == 200
    assert response.json()["info"]["title"] == "parking-api"
