import json
import sqlite3
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from capital_compass.api.web import create_app
from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import ModelMetadata, ModelPreference
from capital_compass.data.history import History
from capital_compass.integrations import brokers


def test_model_choice_survives_restart_without_chat(tmp_path):
    path = tmp_path / "history.sqlite3"
    store = History(path)
    selection = ModelPreference(provider="remote", model="my-deployment")
    store.save_model_preference(selection)
    assert History(path).model_preference() == selection
    with TestClient(
        create_app(Settings(history_db_path=path)), base_url="http://localhost"
    ) as client:
        assert client.get("/api/preferences/model").status_code == 403
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        assert (
            client.get("/api/preferences/model", headers=headers).json() == selection.model_dump()
        )
        assert (
            client.put(
                "/api/preferences/model",
                headers=headers,
                json={"provider": "ollama", "model": "qwen3:4b"},
            ).status_code
            == 200
        )
    assert History(path).model_preference().model == "qwen3:4b"


def test_legacy_model_preference_without_metadata_remains_readable(tmp_path):
    path = tmp_path / "history.sqlite3"
    store = History(path)
    store.save_model_preference(ModelPreference(model="old-model"))
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE preferences SET value=? WHERE key='model'",
            (store.encode(
                json.dumps({"provider": "ollama", "model": "old-model"}), "preferences:model"
             ),),
        )
    assert History(path).model_preference().metadata is None
    assert History(path).model_preference().model == "old-model"


def test_metadata_preference_api_is_persistent_and_bound_to_model_endpoint(tmp_path):
    path = tmp_path / "history.sqlite3"
    metadata = ModelMetadata(
        model="deepseek-r1:14b",
        base_url="http://localhost:11434/v1",
        capabilities=["tools", "thinking"],
        context_length=131072,
        fetched_at=datetime.now(UTC),
    )
    selection = ModelPreference(model=metadata.model, metadata=metadata)
    with TestClient(
        create_app(Settings(_env_file=None, history_db_path=path)), base_url="http://localhost"
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        response = client.put(
            "/api/preferences/model", headers=headers, json=selection.model_dump(mode="json")
        )
        assert response.status_code == 200
        assert response.json() == selection.model_dump(mode="json")
        mismatch = selection.model_dump(mode="json")
        mismatch["metadata"]["base_url"] = "http://localhost:22444/v1"
        assert client.put(
            "/api/preferences/model", headers=headers, json=mismatch
        ).status_code == 400
    assert History(path).model_preference() == selection
    with pytest.raises(ValueError, match="does not match"):
        ModelPreference(model="different-model", metadata=metadata)


def test_legacy_broker_tokens_keep_working_and_names_are_saved_securely(monkeypatch):
    storage = {"value": json.dumps({"legacy-item": "legacy-secret-token"})}
    monkeypatch.setattr(brokers.keyring, "get_password", lambda *args: storage["value"])
    monkeypatch.setattr(
        brokers.keyring,
        "set_password",
        lambda service, username, value: storage.update(value=value),
    )
    broker = brokers.Broker(Settings())
    assert broker._items() == {"legacy-item": "legacy-secret-token"}
    assert broker.connections()[0]["name_available"] is False
    calls = []

    def post(path, payload):
        calls.append(path)
        if path == "item/public_token/exchange":
            return {"item_id": "new-item", "access_token": "new-secret-token"}
        if path == "item/get":
            return {"item": {"institution_id": "ins_1"}}
        if path == "institutions/get_by_id":
            return {"institution": {"name": "Example Broker"}}
        assert path == "item/remove"
        return {}

    monkeypatch.setattr(broker, "_post", post)
    assert broker.exchange("public-token", "Link Broker", "ins_2") == 2
    restored = brokers.Broker(Settings())
    assert restored.connections()[1]["name"] == "Link Broker"
    assert "secret-token" not in json.dumps(restored.connections())
    monkeypatch.setattr(restored, "_post", post)
    assert restored.refresh_connections()[0]["name"] == "Example Broker"
    assert "investments/holdings/get" not in calls
    again = brokers.Broker(Settings())
    assert again.connections()[0]["name"] == "Example Broker"
    assert again._items()["legacy-item"] == "legacy-secret-token"
    monkeypatch.setattr(again, "_post", post)
    again.disconnect()
    assert brokers.Broker(Settings()).connections() == []
