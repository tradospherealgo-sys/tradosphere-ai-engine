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
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}
