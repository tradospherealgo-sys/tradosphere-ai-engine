from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_home_endpoint() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.json() == {
        "status": "online",
        "project": "Tradosphere AI Engine",
    }


def test_health_endpoint() -> None:
    live = client.get("/health/live")
    assert live.status_code == 200
    assert live.json() == {"status": "alive"}
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] in {"healthy", "degraded", "unhealthy"}
    assert isinstance(response.json()["checks"], list)
