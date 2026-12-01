import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from keyring.errors import KeyringError

from capital_compass.api import web
from capital_compass.configuration.config import SECRET_FIELDS, Settings
from capital_compass.configuration.settings_store import SettingsStore
from capital_compass.core.schemas import AppSettingsUpdate, ModelPreference, ResearchRequest
from capital_compass.data.history import ExecutionConflict, History
from capital_compass.integrations.brokers import Broker
from capital_compass.runtime.execution_state import ExecutionConfig, ExecutionState
from capital_compass.security import secure_storage
from capital_compass.security.secure_storage import (
    CredentialStore,
    HistoryCipher,
    StorageProtectionError,
)


def saved_result(summary="Private portfolio report"):
    return {
        "report": {"summary": summary, "suggestions": [], "limitations": ["Dated snapshot"]},
        "evidence": {"portfolio": {"tool": "broker_holdings", "data": {"private_balance": 321.45}}},
    }


def checkpoint(store, turn_id, request, config):
    state = ExecutionState(
        request=request,
        config=ExecutionConfig(**{
            field: getattr(config, field) for field in ExecutionConfig.model_fields
        }),
        structured_tools=True,
    )
    store.executions.checkpoint(state, lambda state: store.executions.save(turn_id, state))
    return state


def test_sensitive_fields_are_encrypted_and_reopen_with_the_same_os_key(tmp_path):
    config = Settings(_env_file=None, history_db_path=tmp_path / "protected.sqlite3")
    store = History(config.history_db_path)
    request = ResearchRequest(model="private-model-name", question="Private account question")
    cid = store.create(request)["id"]
    tid = store.append(cid, request)
    checkpoint(store, tid, request, config)
    store.finish(tid, result=saved_result())
    failed = store.append(cid, request)
    checkpoint(store, failed, request, config)
    store.finish(failed, error="Private account error")
    store.save_model_preference(ModelPreference(model=request.model))
    raw = config.history_db_path.read_bytes()
    for private in (
        request.question, request.model, "Private portfolio report", "private_balance",
        "Private account error",
    ):
        assert private.encode() not in raw
    with store._db() as db:
        assert db.execute("SELECT status FROM turns WHERE id=?", (tid,)).fetchone()[0] == "completed"
        row = db.execute("SELECT request_json,result_json FROM turns WHERE id=?", (tid,)).fetchone()
        assert all(value.startswith(HistoryCipher.prefix) for value in row)
    reopened = History(config.history_db_path)
    turn = reopened.get(cid)["turns"][0]
    assert turn["request"]["question"] == request.question
    assert turn["result"] == saved_result()
    assert reopened.get(cid)["turns"][1]["error"] == "Private account error"
    assert reopened.model_preference().model == request.model
    assert reopened.executions.execution(cid, tid, records=True)["result"] == saved_result()


def test_missing_key_fails_without_replacing_key_or_history(tmp_path, isolated_credentials):
    path = tmp_path / "protected.sqlite3"
    store = History(path)
    cid = store.create(ResearchRequest(model="test", question="Private question"))["id"]
    original = path.read_bytes()
    isolated_credentials.entries.clear()
    with pytest.raises(StorageProtectionError, match="key is missing"):
        History(path).get(cid)
    assert not isolated_credentials.entries
    assert path.read_bytes() == original


@pytest.mark.parametrize("damage", ["tamper", "move", "plaintext"])
def test_authenticated_fields_cannot_be_modified_moved_or_replaced_with_plaintext(tmp_path, damage):
    store = History(tmp_path / "protected.sqlite3")
    cid = store.create(ResearchRequest(model="test", question="Private question"))["id"]
    with store._db() as db:
        row = db.execute("SELECT title,model FROM conversations WHERE id=?", (cid,)).fetchone()
        if damage == "tamper":
            value = row["title"][:-6] + "AAAAAA"
        elif damage == "move":
            value = row["model"]
        else:
            value = "Private injected question"
        db.execute("UPDATE conversations SET title=? WHERE id=?", (value, cid))
    with pytest.raises(StorageProtectionError):
        History(store.path).get(cid)


def test_plaintext_database_is_rejected_without_migration_or_deletion(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE preferences(key TEXT,value TEXT)")
        db.execute("INSERT INTO preferences VALUES('model','Private legacy model')")
    original = path.read_bytes()
    with pytest.raises(StorageProtectionError, match="older unencrypted format"):
        History(path).list()
    assert path.read_bytes() == original


def test_unapproved_keyring_is_rejected_before_credentials_are_accessed(monkeypatch, tmp_path):
    class PlaintextBackend:
        def get_password(self, *args):
            pytest.fail("Unapproved backend was read")

        def set_password(self, *args):
            pytest.fail("Unapproved backend was written")

        def delete_password(self, *args):
            pytest.fail("Unapproved backend was changed")

    monkeypatch.setattr(secure_storage.keyring, "get_keyring", PlaintextBackend)
    config = Settings(_env_file=None, history_db_path=tmp_path / "protected.sqlite3")
    for operation in (
        lambda: CredentialStore().get_password("test", "user"),
        lambda: CredentialStore().set_password("test", "user", "secret"),
        lambda: CredentialStore().delete_password("test", "user"),
        lambda: History(tmp_path / "protected.sqlite3").list(),
        lambda: SettingsStore(config, History(config.history_db_path)),
        lambda: Broker(config).connections(),
    ):
        with pytest.raises(StorageProtectionError, match="backends are not allowed"):
            operation()


def test_locked_keyring_fails_without_plaintext_history_fallback(monkeypatch, tmp_path, isolated_credentials):
    def locked(*args):
        raise KeyringError("Private backend error")

    monkeypatch.setattr(isolated_credentials, "get_password", locked)
    monkeypatch.setattr(isolated_credentials, "set_password", locked)
    with pytest.raises(StorageProtectionError, match="unavailable") as error:
        History(tmp_path / "protected.sqlite3").list()
    assert "Private" not in str(error.value)
    assert b"Private" not in (tmp_path / "protected.sqlite3").read_bytes()


@pytest.mark.parametrize("field", SECRET_FIELDS)
@pytest.mark.parametrize("lowercase", [False, True])
def test_dotenv_secrets_are_rejected_even_when_overridden(tmp_path, field, lowercase):
    dotenv = tmp_path / ".env"
    name = field if lowercase else field.upper()
    dotenv.write_text(f"{name}=private-file-secret\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not allowed in .env") as error:
        Settings(_env_file=dotenv, **{field: "different-explicit-secret"})
    assert "private-file-secret" not in str(error.value)
    assert "different-explicit-secret" not in str(error.value)


def test_nonsecret_dotenv_and_session_environment_secrets_remain_supported(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text("MAX_AGENT_STEPS=6\nPLAID_SECRET=\n", encoding="utf-8")
    monkeypatch.setenv("PLAID_SECRET", "session-only-secret")
    config = Settings(_env_file=dotenv)
    assert config.max_agent_steps == 6
    assert config.plaid_secret.get_secret_value() == "session-only-secret"


def test_settings_rollback_when_protected_history_cannot_be_saved(monkeypatch, tmp_path):
    base = Settings(_env_file=None, history_db_path=tmp_path / "protected.sqlite3")
    configuration = SettingsStore(base, History(base.history_db_path), load_saved=False)

    def fail(*args):
        raise StorageProtectionError("Protected history unavailable")

    monkeypatch.setattr(configuration.history, "save_model_preference", fail)
    with pytest.raises(StorageProtectionError):
        configuration.save(AppSettingsUpdate(plaid_secret="unsaved-secret"))
    assert configuration.snapshot().plaid_secret.get_secret_value() == ""
    assert CredentialStore().get_password(configuration.service, configuration.username) is None


def test_clear_context_keeps_history_but_excludes_old_turns_and_checkpoint_resumes(tmp_path):
    config = Settings(_env_file=None, history_db_path=tmp_path / "protected.sqlite3")
    store = History(config.history_db_path)
    request = ResearchRequest(model="test", question="Old portfolio question")
    cid = store.create(request)["id"]
    completed = store.append(cid, request)
    store.finish(completed, result=saved_result())
    failed = store.append(cid, request)
    checkpoint(store, failed, request, config)
    store.finish(failed, error="Retryable failure")
    assert store.execution(cid, failed)["can_resume"]
    store.clear_context(cid)
    reopened = History(config.history_db_path)
    conversation = reopened.get(cid)
    assert len(conversation["turns"]) == 2
    assert conversation["turns"][0]["result"] == saved_result()
    assert conversation["context_after_turn"] == failed
    assert conversation["turns"][1]["execution"]["context_cleared"]
    assert not reopened.execution(cid, failed)["can_resume"]
    with pytest.raises(ExecutionConflict, match="predates Clear context"):
        reopened.resume_execution(cid, failed)
    later = reopened.append(cid, request)
    checkpoint(reopened, later, request, config)
    reopened.finish(later, error="New failure")
    assert reopened.execution(cid, later)["can_resume"]
    assert reopened.resume_execution(cid, later).request == request


def test_clear_context_api_authorization_replay_and_new_turns(monkeypatch, tmp_path):
    seen = []

    class Agent:
        def __init__(self, *args):
            pass

        def run(self, request, history, **kwargs):
            seen.append(history)
            return saved_result(request.question)

    monkeypatch.setattr(web, "Agent", Agent)
    config = Settings(_env_file=None, history_db_path=tmp_path / "protected.sqlite3")
    with TestClient(web.create_app(config), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        request = ResearchRequest(model="test", question="Original question").model_dump()
        cid = client.post("/api/conversations", headers=headers, json=request).json()["id"]
        chat = {**request, "conversation_id": cid}
        assert client.post("/api/chat", headers=headers, json=chat).status_code == 200
        assert client.post("/api/chat", headers=headers, json=chat).status_code == 200
        assert len(seen[-1]) == 1
        path = f"/api/conversations/{cid}/context/clear"
        assert client.post(path).status_code == 403
        assert client.post("/api/conversations/missing/context/clear", headers=headers).status_code == 404
        response = client.post(path, headers=headers)
        assert response.status_code == 200
        assert len(response.json()["turns"]) == 2
        assert client.post("/api/chat", headers=headers, json=chat).status_code == 200
        assert seen[-1] == []
        assert client.post("/api/chat", headers=headers, json=chat).status_code == 200
        assert len(seen[-1]) == 1
        assert len(client.get(f"/api/conversations/{cid}", headers=headers).json()["turns"]) == 4


def test_context_reset_cannot_race_an_active_reply(monkeypatch, tmp_path):
    entered, release = Event(), Event()

    class BlockingAgent:
        def __init__(self, *args):
            pass

        def run(self, *args, **kwargs):
            entered.set()
            assert release.wait(5)
            return saved_result()

    monkeypatch.setattr(web, "Agent", BlockingAgent)
    config = Settings(_env_file=None, history_db_path=tmp_path / "protected.sqlite3")
    with TestClient(web.create_app(config), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        request = ResearchRequest(model="test", question="Original question").model_dump()
        cid = client.post("/api/conversations", headers=headers, json=request).json()["id"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(
                client.post, "/api/chat", headers=headers, json={**request, "conversation_id": cid}
            )
            try:
                assert entered.wait(5)
                response = client.post(
                    f"/api/conversations/{cid}/context/clear", headers=headers
                )
                assert response.status_code == 409
            finally:
                release.set()
            assert running.result(timeout=5).status_code == 200
