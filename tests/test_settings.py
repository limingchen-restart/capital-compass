import json
import sqlite3
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from keyring.errors import KeyringError

from capital_compass.api import web
from capital_compass.configuration import settings_store
from capital_compass.configuration.config import Settings
from capital_compass.configuration.settings_store import SettingsStore, load_runtime_settings
from capital_compass.core.schemas import AppSettingsUpdate, ModelMetadata
from capital_compass.data.history import History


@pytest.fixture
def secure_storage(monkeypatch):
    entries = {}
    monkeypatch.setattr(
        settings_store.keyring, "get_password", lambda service, user: entries.get((service, user))
    )
    monkeypatch.setattr(
        settings_store.keyring,
        "set_password",
        lambda service, user, value: entries.update({(service, user): value}),
    )
    monkeypatch.setattr(
        settings_store.keyring,
        "delete_password",
        lambda service, user: entries.pop((service, user)),
    )
    return entries


def store(tmp_path):
    base = Settings(history_db_path=tmp_path / "history.sqlite3")
    return SettingsStore(base, History(base.history_db_path), load_saved=False)


def test_settings_survive_restart_and_only_expose_presence(tmp_path, secure_storage):
    configuration = store(tmp_path)
    update = AppSettingsUpdate(
        provider="ollama",
        model="deployment",
        remote_api_key="remote-test-secret",
        plaid_secret="broker-test-secret",
        tavily_api_key="search-test-secret",
        plaid_client_id="test-client",
        default_horizon_years=12,
        context_window_tokens=32768,
        max_output_tokens=8192,
    )
    view = configuration.save(update)
    assert view["model"] == {"provider": "ollama", "model": "deployment", "metadata": None}
    assert all(view["secrets"].values())
    assert "test-secret" not in json.dumps(view)
    restored = SettingsStore(configuration.snapshot(), configuration.history)
    assert restored.view() == view
    assert restored.snapshot().context_window_tokens == 32768
    assert restored.snapshot().max_output_tokens == 8192
    assert restored.snapshot().remote_api_key.get_secret_value() == "remote-test-secret"
    assert load_runtime_settings(configuration.snapshot()).default_horizon_years == 12


def test_blank_preserves_secrets_and_clear_is_explicit(tmp_path, secure_storage):
    configuration = store(tmp_path)
    configuration.save(AppSettingsUpdate(remote_api_key="keep-me"))
    configuration.save(AppSettingsUpdate(model="local-model"))
    assert configuration.snapshot().remote_api_key.get_secret_value() == "keep-me"
    configuration.save(AppSettingsUpdate(clear_remote_api_key=True))
    assert not configuration.view()["secrets"]["remote_api_key"]
    with pytest.raises(ValueError, match="replacement or removal"):
        configuration.save(AppSettingsUpdate(remote_api_key="new", clear_remote_api_key=True))


def test_selected_metadata_is_saved_with_model_and_restored_without_discovery(
    tmp_path, secure_storage
):
    configuration = store(tmp_path)
    metadata = ModelMetadata(
        model="deepseek-r1:14b",
        base_url="http://localhost:11434/v1",
        capabilities=["tools", "thinking", "completion"],
        context_length=131072,
        architecture="qwen2",
        parameter_size="14.8B",
        quantization_level="Q4_K_M",
        fetched_at=datetime.now(UTC),
    )
    update = AppSettingsUpdate(model=metadata.model, metadata=metadata)
    view = configuration.save(update)
    assert view["model"]["metadata"] == metadata.model_dump(mode="json")
    restored = SettingsStore(configuration.snapshot(), History(configuration.history.path))
    assert restored.view() == view
    assert restored.snapshot().context_window_tokens == 16384
    assert "capabilities" not in next(iter(secure_storage.values()))
    configuration.save(AppSettingsUpdate(model="manually-entered-model"))
    assert configuration.history.model_preference().metadata is None


@pytest.mark.parametrize(
    "values, error",
    [
        ({"model": "other-model"}, "does not match"),
        ({"ollama_base_url": "http://localhost:22444/v1"}, "different endpoint"),
        ({"provider": "remote"}, "does not match"),
    ],
)
def test_mismatched_metadata_is_rejected_before_writing_credentials(
    tmp_path, secure_storage, values, error
):
    metadata = ModelMetadata(
        model="deepseek-r1:14b",
        base_url="http://localhost:11434/v1",
        capabilities=["tools"],
        fetched_at=datetime.now(UTC),
    )
    configuration = store(tmp_path)
    with pytest.raises(ValueError, match=error):
        configuration.save(
            AppSettingsUpdate(**{"model": metadata.model, "metadata": metadata, **values})
        )
    assert not secure_storage
    assert configuration.history.model_preference().metadata is None


@pytest.mark.parametrize(
    "values",
    [
        {"ollama_base_url": "https://external.example/v1"},
        {"remote_base_url": "http://external.example/v1"},
        {"remote_base_url": "https://user:password@example.com/v1"},
        {"remote_base_url": "https://example.com/v1?key=private"},
        {"remote_auth": "azure_cli", "remote_base_url": "https://example.com/openai/v1"},
        {"plaid_redirect_uri": "http://example.com/callback"},
    ],
)
def test_invalid_settings_never_persist(tmp_path, secure_storage, values):
    configuration = store(tmp_path)
    before = configuration.snapshot()
    with pytest.raises(ValueError):
        configuration.save(AppSettingsUpdate(**values))
    assert not secure_storage
    assert configuration.snapshot() == before


def test_secure_save_failure_leaves_runtime_unchanged(tmp_path, secure_storage, monkeypatch):
    configuration = store(tmp_path)

    def fail(*args):
        raise KeyringError("private storage details")

    monkeypatch.setattr(settings_store.keyring, "set_password", fail)
    with pytest.raises(ValueError, match="OS credential storage"):
        configuration.save(AppSettingsUpdate(default_horizon_years=30))
    assert configuration.snapshot().default_horizon_years != 30


def test_corrupt_saved_settings_fail_without_exposing_contents(tmp_path, secure_storage):
    configuration = store(tmp_path)
    secure_storage[(SettingsStore.service, SettingsStore.username)] = '{"private-secret":'
    with pytest.raises(ValueError, match="Saved settings are invalid") as error:
        SettingsStore(configuration.snapshot(), configuration.history)
    assert "private-secret" not in str(error.value)


def test_saved_settings_reach_broker_calls(tmp_path, secure_storage, monkeypatch):
    observed = {}

    class FakeBroker:
        def __init__(self, settings):
            observed["settings"] = settings

        def link_token(self):
            return "link-token"

    monkeypatch.setattr(web, "Broker", FakeBroker)
    with TestClient(
        web.create_app(Settings(history_db_path=tmp_path / "history.sqlite3")),
        base_url="http://localhost",
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        response = client.put(
            "/api/settings",
            headers=headers,
            json={"plaid_client_id": "updated-client", "plaid_secret": "updated-secret"},
        )
        assert response.status_code == 200
        assert client.post("/api/broker/link", headers=headers).json() == {
            "link_token": "link-token"
        }
        assert observed["settings"].plaid_client_id == "updated-client"
        assert observed["settings"].plaid_secret.get_secret_value() == "updated-secret"


@pytest.mark.parametrize("existing", [False, True])
def test_database_failure_rolls_back_secure_settings(
    tmp_path, secure_storage, monkeypatch, existing
):
    configuration = store(tmp_path)
    if existing:
        configuration.save(AppSettingsUpdate(model="before"))
    before = secure_storage.copy()

    def fail(*args):
        raise sqlite3.OperationalError("disk unavailable")

    monkeypatch.setattr(configuration.history, "save_model_preference", fail)
    with pytest.raises(sqlite3.Error):
        configuration.save(AppSettingsUpdate(model="after", remote_api_key="not-saved"))
    assert secure_storage == before
    assert not configuration.view()["secrets"]["remote_api_key"]


def test_settings_api_preview_runtime_and_redaction(tmp_path, secure_storage, monkeypatch):
    observed = {}

    class FakeProvider:
        def __init__(self, settings, provider):
            observed["settings"] = settings
            observed["provider"] = provider

        def models(self):
            return ["test-model"]

        def describe_model(self, model):
            return ModelMetadata(
                model=model,
                base_url=observed["settings"].ollama_base_url,
                capabilities=["tools", "thinking", "completion"],
                context_length=131072,
                fetched_at=datetime(2026, 11, 9, tzinfo=UTC),
            )

    monkeypatch.setattr(web, "Provider", FakeProvider)
    settings = Settings(history_db_path=tmp_path / "history.sqlite3")
    with TestClient(web.create_app(settings), base_url="http://localhost") as client:
        assert client.get("/api/settings").status_code == 403
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        update = AppSettingsUpdate(
            provider="ollama", model="test-model", remote_api_key="private-key"
        ).model_dump(mode="json")
        # SecretStr masks during normal serialization; the browser sends the replacement itself.
        update["remote_api_key"] = "private-key"
        response = client.post("/api/settings/models", headers=headers, json=update)
        discovery = response.json()
        assert discovery["models"] == ["test-model"]
        assert discovery["metadata_errors"] == {}
        assert discovery["model_metadata"]["test-model"]["capabilities"] == [
            "tools", "thinking", "completion"
        ]
        assert not secure_storage
        assert observed["settings"].remote_api_key.get_secret_value() == "private-key"
        assert client.get("/api/settings", headers=headers).json()["model"]["model"] == ""
        update["metadata"] = discovery["model_metadata"]["test-model"]
        response = client.put("/api/settings", headers=headers, json=update)
        assert response.status_code == 200
        assert response.json()["model"]["metadata"] == update["metadata"]
        assert "private-key" not in response.text
        client.get("/api/models?provider=ollama", headers=headers)
        assert observed["provider"] == "ollama"
        assert observed["settings"].remote_api_key.get_secret_value() == "private-key"
        response = client.put(
            "/api/settings", headers=headers, json={**update, "remote_api_key": "s" * 4097}
        )
        assert response.status_code == 422
        assert "s" * 100 not in response.text
    with TestClient(
        web.create_app(settings, load_saved_settings=True), base_url="http://localhost"
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        assert client.get("/api/settings", headers=headers).json()["model"]["model"] == "test-model"
        assert client.get("/api/settings", headers=headers).json()["model"]["metadata"] == (
            update["metadata"]
        )


@pytest.mark.parametrize("failure", ["invalid", "timeout"])
def test_discovery_keeps_all_names_and_reports_partial_metadata_failures(
    tmp_path, secure_storage, monkeypatch, failure
):
    class FakeProvider:
        def __init__(self, settings, provider):
            pass

        def models(self):
            return ["working", "embedding", "broken"]

        def describe_model(self, model):
            if model == "broken":
                if failure == "timeout":
                    raise httpx.ReadTimeout(
                        "private metadata failure",
                        request=httpx.Request("POST", "http://localhost:11434/api/show"),
                    )
                raise ValueError("private malformed metadata")
            return ModelMetadata(
                model=model,
                base_url="http://localhost:11434/v1",
                capabilities=["tools", "completion"] if model == "working" else ["embedding"],
                fetched_at=datetime.now(UTC),
            )

    monkeypatch.setattr(web, "Provider", FakeProvider)
    with TestClient(
        web.create_app(Settings(history_db_path=tmp_path / "history.sqlite3")),
        base_url="http://localhost",
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        for method, path in [("POST", "/api/settings/models"), ("GET", "/api/models")]:
            response = client.request(
                method, path, headers=headers, **({"json": {}} if method == "POST" else {})
            )
            assert response.status_code == 200
            data = response.json()
            assert data["models"] == ["working", "embedding", "broken"]
            assert set(data["model_metadata"]) == {"working", "embedding"}
            assert data["model_metadata"]["embedding"]["capabilities"] == ["embedding"]
            assert data["model_metadata"]["embedding"]["context_length"] is None
            assert set(data["metadata_errors"]) == {"broken"}
            assert "private" not in response.text
        assert client.get("/api/preferences/model", headers=headers).json()["model"] == ""
        assert not secure_storage


def test_cannot_save_settings_during_research(tmp_path, secure_storage, monkeypatch):
    class FakeAgent:
        def __init__(self, settings):
            pass

        def run(self, body):
            response = client.put("/api/settings", headers=headers, json={})
            assert response.status_code == 409
            return {"test": "complete"}

    monkeypatch.setattr(web, "Agent", FakeAgent)
    with TestClient(
        web.create_app(Settings(history_db_path=tmp_path / "history.sqlite3")),
        base_url="http://localhost",
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        response = client.post(
            "/api/research", headers=headers, json={"model": "test", "question": "Compare funds"}
        )
        assert response.status_code == 200
        assert not secure_storage
