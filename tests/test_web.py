from html.parser import HTMLParser

import httpx
from fastapi.testclient import TestClient

from capital_compass.api import web
from capital_compass.api.web import create_app
from capital_compass.configuration.config import Settings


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


def test_send_button_is_icon_only_and_accessibly_labeled(tmp_path):
    class SendMarkup(HTMLParser):
        def __init__(self):
            super().__init__()
            self.button = None
            self.icon = None
            self.in_button = False
            self.text = ""

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            if tag == "button" and attributes.get("id") == "submit":
                self.button = attributes
                self.in_button = True
            if tag == "svg" and self.in_button:
                self.icon = attributes

        def handle_endtag(self, tag):
            if tag == "button":
                self.in_button = False

        def handle_data(self, data):
            if self.in_button:
                self.text += data.strip()

    settings = Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")
    with TestClient(create_app(settings), base_url="http://localhost") as c:
        markup = SendMarkup()
        markup.feed(c.get("/").text)
        assert markup.button["type"] == "submit"
        assert markup.button["aria-label"] == "Send message"
        assert markup.button["title"] == "Send message"
        assert markup.button["aria-busy"] == "false"
        assert markup.icon["aria-hidden"] == "true"
        assert not markup.text


def test_chat_navigation_and_permissions_are_accessible():
    class WorkspaceMarkup(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack = []
            self.nodes = {}

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            identifier = attributes.get("id")
            if identifier:
                assert identifier not in self.nodes
                self.nodes[identifier] = (tag, attributes, [item[1].get("id") for item in self.stack])
            if tag not in {"meta", "link", "input", "br", "hr"}:
                self.stack.append((tag, attributes))

        def handle_endtag(self, tag):
            while self.stack:
                if self.stack.pop()[0] == tag:
                    break

    with client() as c:
        markup = WorkspaceMarkup()
        markup.feed(c.get("/").text)
        nodes = markup.nodes
        assert nodes["workspace-sidebar"][0] == "aside"
        assert nodes["history-list"][0] == "nav"
        assert nodes["history-list"][1]["aria-label"] == "Conversation history"
        assert nodes["history-search"][1]["type"] == "search"
        for identifier in ("new-chat", "history-search", "history-list", "open-settings", "open-finance"):
            assert "workspace-sidebar" in nodes[identifier][2]
        assert nodes["sidebar-toggle"][1]["aria-controls"] == "workspace-sidebar"
        assert nodes["sidebar-toggle"][1]["aria-expanded"] == "true"
        assert nodes["sidebar-backdrop"][1]["aria-label"] == "Close navigation"
        assert "research" in nodes["active-model"][2]
        assert nodes["context-tools"][0] == "details"
        assert "open" not in nodes["context-tools"][1]
        for identifier in ("include", "include-finance", "search-consent", "compact-context"):
            assert "context-tools" in nodes[identifier][2]
            assert nodes[identifier][1]["type"] == "checkbox"
            assert "checked" not in nodes[identifier][1]
        assert nodes["delete-chat"][1]["aria-label"] == "Delete chat"


def test_activity_log_starts_collapsed_with_live_summary():
    class ActivityMarkup(HTMLParser):
        def __init__(self):
            super().__init__()
            self.details = None
            self.in_summary = False
            self.live_summary = False

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            if tag == "details" and attributes.get("id") == "activity-details":
                self.details = attributes
            if tag == "summary":
                self.in_summary = True
            if attributes.get("id") == "activity-current":
                self.live_summary = self.in_summary and attributes.get("role") == "status"

        def handle_endtag(self, tag):
            if tag == "summary":
                self.in_summary = False

    with client() as c:
        markup = ActivityMarkup()
        markup.feed(c.get("/").text)
        assert markup.details is not None
        assert "open" not in markup.details
        assert markup.live_summary


def test_model_picker_separates_discovered_choices_from_manual_entry():
    class ModelMarkup(HTMLParser):
        def __init__(self):
            super().__init__()
            self.fields = {}

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            if attributes.get("id") in ("models", "model"):
                self.fields[attributes["id"]] = (tag, attributes)

    with client() as c:
        markup = ModelMarkup()
        markup.feed(c.get("/").text)
        assert markup.fields["models"][0] == "select"
        assert "disabled" in markup.fields["models"][1]
        assert markup.fields["model"][0] == "input"
        assert "list" not in markup.fields["model"][1]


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
        assert "Settings > Brokers" in response.json()["detail"]
        assert ".env" not in response.json()["detail"]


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
        assert "temporarily disabled" in response.json()["detail"]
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
