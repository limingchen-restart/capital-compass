import httpx
from fastapi.testclient import TestClient

from capital_compass import web
from capital_compass.config import Settings
from capital_compass.web import create_app


def client():
    return TestClient(create_app(Settings()), base_url="http://localhost")


def test_ui_and_session():
    with client() as c:
        assert "CapitalCompass" in c.get("/").text
        assert c.get("/static/app.js").status_code == 200
        response = c.get("/api/session")
        assert response.status_code == 200
        assert len(response.json()["token"]) > 20
        assert response.headers["cache-control"] == "no-store"


def test_api_requires_token():
    with client() as c:
        assert c.post("/api/broker/link").status_code == 403
        assert c.get("/api/broker/holdings").status_code == 403


def test_research_read_timeout_is_actionable_and_releases_lock(monkeypatch):
    class SlowAgent:
        def __init__(self, settings):
            pass

        def run(self, body):
            raise httpx.ReadTimeout(
                "private upstream message",
                request=httpx.Request("POST", "http://localhost:11434/v1/chat/completions"),
            )

    monkeypatch.setattr(web, "Agent", SlowAgent)
    with client() as c:
        token = c.get("/api/session").json()["token"]
        for _ in range(2):
            response = c.post(
                "/api/research",
                headers={"X-Session-Token": token},
                json={"model": "test", "question": "private question"},
            )
            assert response.status_code == 502
            assert "MODEL_TIMEOUT_SECONDS" in response.json()["detail"]
            assert "private" not in response.text


def test_stale_session_instructs_refresh():
    with client() as c:
        response = c.get("/api/models", headers={"X-Session-Token": "old-token"})
        assert response.status_code == 403
        assert "Refresh" in response.json()["detail"]


def test_unconfigured_broker_shows_actionable_error():
    settings = Settings(plaid_client_id="", plaid_secret="")
    with TestClient(create_app(settings), base_url="http://localhost") as c:
        token = c.get("/api/session").json()["token"]
        response = c.post("/api/broker/link", headers={"X-Session-Token": token})
        assert response.status_code == 400
        assert "PLAID_CLIENT_ID" in response.json()["detail"]
        assert "restart the server" in response.json()["detail"]


def test_foreign_origin_and_host_denied():
    with client() as c:
        assert c.get("/api/session", headers={"Origin": "https://evil.example"}).status_code == 403
        assert c.get("/api/session", headers={"Host": "evil.example"}).status_code == 400


def test_remote_consent_error_and_validation():
    with client() as c:
        token = c.get("/api/session").json()["token"]
        headers = {"X-Session-Token": token}
        response = c.post(
            "/api/research",
            headers=headers,
            json={
                "provider": "remote",
                "model": "test",
                "question": "Test",
            },
        )
        assert response.status_code == 400
        assert "consent" in response.json()["detail"]
        assert (
            c.post(
                "/api/research",
                headers=headers,
                json={
                    "model": "test",
                    "question": "Test",
                    "horizon_years": 0,
                },
            ).status_code
            == 422
        )
