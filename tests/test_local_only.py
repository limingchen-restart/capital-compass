import json

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from capital_compass import cli
from capital_compass.api import web
from capital_compass.configuration import settings_store
from capital_compass.configuration.config import Settings
from capital_compass.configuration.settings_store import SavedSettings, SettingsStore
from capital_compass.core.schemas import ModelPreference, ResearchRequest
from capital_compass.data.history import History


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("GET", "/api/models?provider=remote", None),
        ("POST", "/api/settings/models", {"provider": "remote"}),
        ("PUT", "/api/settings", {"provider": "remote"}),
        ("PUT", "/api/preferences/model", {"provider": "remote", "model": "test"}),
        ("POST", "/api/research", {"provider": "remote", "model": "test", "question": "Test"}),
        ("POST", "/api/conversations", {"provider": "remote", "model": "test", "question": "Test"}),
        (
            "POST",
            "/api/chat",
            {
                "provider": "remote",
                "model": "test",
                "question": "Test",
                "conversation_id": "missing",
                "consent_remote": True,
                "include_portfolio": True,
            },
        ),
    ],
)
def test_remote_api_rejected_before_providers_storage_or_agent(
    tmp_path, monkeypatch, method, path, payload
):
    def unexpected(*args, **kwargs):
        pytest.fail("Disabled remote request reached a provider, agent or credential store")

    monkeypatch.setattr(web, "Provider", unexpected)
    monkeypatch.setattr(web, "Agent", unexpected)
    monkeypatch.setattr(settings_store.keyring, "get_password", unexpected)
    monkeypatch.setattr(settings_store.keyring, "set_password", unexpected)
    settings = Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")
    with TestClient(web.create_app(settings), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        response = client.request(method, path, headers=headers, json=payload)
        assert response.status_code == 400
        assert "temporarily disabled" in response.json()["detail"]
        assert client.get("/api/conversations", headers=headers).json()["conversations"] == []


@pytest.mark.parametrize(
    "arguments",
    [
        ["models", "--provider", "remote"],
        ["research", "Test", "--model", "test", "--provider", "remote", "--consent-remote"],
    ],
)
def test_remote_cli_rejected_before_loading_credentials(monkeypatch, arguments):
    def unexpected(*args):
        pytest.fail("Disabled remote command accessed runtime credentials")

    monkeypatch.setattr(cli, "load_runtime_settings", unexpected)
    result = CliRunner().invoke(cli.app, arguments)
    assert result.exit_code == 1
    assert "temporarily disabled" in result.output


def test_legacy_remote_chats_defaults_and_credentials_survive(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")
    history = History(settings.history_db_path)
    preference = ModelPreference(provider="remote", model="old-remote")
    history.save_model_preference(preference)
    chat = history.create(
        ResearchRequest(provider="remote", model="old-remote", question="Historical question")
    )
    saved = SavedSettings(remote_api_key="test-only-key", remote_models="old-remote")
    payload = json.dumps({**saved.model_dump(mode="json"), "remote_api_key": "test-only-key"})
    monkeypatch.setattr(settings_store.keyring, "get_password", lambda *args: payload)
    with TestClient(
        web.create_app(settings, load_saved_settings=True), base_url="http://localhost"
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        view = client.get("/api/settings", headers=headers).json()
        assert view["model"] == preference.model_dump()
        assert view["secrets"]["remote_api_key"]
        assert client.get(f"/api/conversations/{chat['id']}", headers=headers).status_code == 200
        assert history.model_preference() == preference
        restored = SettingsStore(settings, history).snapshot()
        assert restored.remote_models == "old-remote"
        assert restored.remote_api_key.get_secret_value() == "test-only-key"
        assert client.delete(f"/api/conversations/{chat['id']}", headers=headers).status_code == 200
        assert history.model_preference() == preference
