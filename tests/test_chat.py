import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from capital_compass.api import web
from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import ResearchRequest
from capital_compass.data.history import ConversationNotFound, History
from capital_compass.runtime import agent_orchestrator as agent
from capital_compass.runtime import planner, tool_executor
from capital_compass.runtime.context_manager import HISTORY_CHAR_BUDGET


def request(**kwargs):
    return {"model": "test", "question": "Compare VTI and BND", **kwargs}


def result():
    return {
        "run_id": "test-run",
        "created_at": "2026-11-08T00:00:00+00:00",
        "report": {
            "summary": "General comparison",
            "suggestions": [],
            "limitations": ["Personal suitability unknown."],
        },
        "evidence": {},
        "tool_errors": [],
        "disclaimer": "Research only.",
    }


def test_history_survives_restarts_and_deletes_turns(tmp_path):
    path = tmp_path / "history.sqlite3"
    store = History(path)
    body = ResearchRequest(**request())
    chat = store.create(body)
    turn_id = store.append(chat["id"], body)
    store.finish(turn_id, result=result())
    restored = History(path)
    assert restored.get(chat["id"])["turns"][0]["result"] == result()
    assert restored.list()[0]["title"] == "Compare VTI and BND"
    restored.delete(chat["id"])
    assert restored.list() == []
    with pytest.raises(ConversationNotFound):
        restored.get(chat["id"])
    import sqlite3

    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 0


@pytest.mark.parametrize("fail", [False, True])
def test_activity_is_live_authenticated_bounded_and_reports_failures(monkeypatch, tmp_path, fail):
    entered = Event()
    release = Event()

    class SlowAgent:
        def __init__(self, settings):
            pass

        def run(self, body, history, progress, control=None, **kwargs):
            progress("model", "Waiting for the model response.")
            entered.set()
            assert release.wait(5), "Test did not release the simulated model."
            if fail:
                raise ValueError("Simulated research error.")
            for index in range(250):
                progress("tool", f"Tool activity {index}.")
            return result()

    monkeypatch.setattr(web, "Agent", SlowAgent)
    with TestClient(
        web.create_app(Settings(history_db_path=tmp_path / "history.sqlite3")),
        base_url="http://localhost",
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        chat = client.post("/api/conversations", headers=headers, json=request()).json()
        other = client.post("/api/conversations", headers=headers, json=request()).json()
        path = f"/api/conversations/{chat['id']}/activity"
        assert client.get(path).status_code == 403
        assert client.get(path, headers=headers).json()["status"] == "idle"
        assert client.get("/api/conversations/missing/activity", headers=headers).status_code == 404
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(
                client.post,
                "/api/chat",
                headers=headers,
                json=request(conversation_id=chat["id"]),
            )
            try:
                assert entered.wait(5), "The simulated model did not start."
                live = client.get(path, headers=headers).json()
                assert live["status"] == "running"
                assert live["events"][-1]["stage"] == "model"
                assert live["turn_id"] is not None
                assert client.put(
                    "/api/settings", headers=headers, json={"model": "qwen3:4b"}
                ).status_code == 409
                assert client.post(
                    "/api/chat", headers=headers,
                    json=request(conversation_id=chat["id"], model="qwen3:4b"),
                ).status_code == 409
                assert client.get(
                    f"/api/conversations/{chat['id']}", headers=headers
                ).json()["model"] == "test"
                assert client.get(
                    f"/api/conversations/{other['id']}/activity", headers=headers
                ).json() == {"turn_id": None, "status": "idle", "events": []}
            finally:
                release.set()
            assert response.result(timeout=5).status_code == (400 if fail else 200)
        final = client.get(path, headers=headers).json()
        assert final["status"] == ("failed" if fail else "completed")
        assert final["events"][-1]["stage"] == final["status"]
        assert len(final["events"]) <= 200
        assert [event["id"] for event in final["events"]] == sorted(
            event["id"] for event in final["events"]
        )
        if not fail:
            assert len(final["events"]) == 200


def test_interrupted_turn_is_explicit_after_restart(tmp_path):
    path = tmp_path / "history.sqlite3"
    store = History(path)
    body = ResearchRequest(**request())
    chat = store.create(body)
    store.append(chat["id"], body)
    turn = History(path).get(chat["id"])["turns"][0]
    assert turn["status"] == "failed"
    assert "restarted" in turn["error"]


def test_chat_passes_previous_turns_and_persists_failed_reply(monkeypatch, tmp_path):
    contexts = []

    class FakeAgent:
        def __init__(self, settings):
            pass

        def run(self, body, history, progress=None, control=None, **kwargs):
            contexts.append(history)
            if body.question == "Fail":
                raise httpx.ReadTimeout(
                    "private failure",
                    request=httpx.Request("POST", "http://localhost:11434/v1/chat/completions"),
                )
            return result()

    monkeypatch.setattr(web, "Agent", FakeAgent)
    settings = Settings(history_db_path=tmp_path / "history.sqlite3")
    with TestClient(web.create_app(settings), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        chat = client.post("/api/conversations", headers=headers, json=request()).json()
        body = request(conversation_id=chat["id"])
        assert client.post("/api/chat", headers=headers, json=body).status_code == 200
        body["question"] = "Which one has lower volatility?"
        assert client.post("/api/chat", headers=headers, json=body).status_code == 200
        assert contexts[0] == []
        assert contexts[1][0]["request"]["question"] == "Compare VTI and BND"
        body["question"] = "Fail"
        assert client.post("/api/chat", headers=headers, json=body).status_code == 502
        saved = client.get(f"/api/conversations/{chat['id']}", headers=headers).json()
        assert len(saved["turns"]) == 3
        assert saved["turns"][-1]["status"] == "failed"
        assert "private failure" not in saved["turns"][-1]["error"]

    with TestClient(web.create_app(settings), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        assert (
            len(client.get(f"/api/conversations/{chat['id']}", headers=headers).json()["turns"])
            == 3
        )
        assert client.delete(f"/api/conversations/{chat['id']}", headers=headers).status_code == 200
        assert client.get(f"/api/conversations/{chat['id']}", headers=headers).status_code == 404


def test_compact_request_and_context_usage_are_persisted_without_rewriting_history(
    monkeypatch, tmp_path
):
    class FakeAgent:
        def __init__(self, settings):
            assert settings.context_window_tokens == 16384

        def run(self, body, history, progress=None, control=None, **kwargs):
            assert body.compact_context
            answer = result()
            answer["context_usage"] = {
                "estimated_input_tokens": 2000, "input_budget_tokens": 11776,
                "shortened_messages": 1, "compact_requested": True,
            }
            return answer

    monkeypatch.setattr(web, "Agent", FakeAgent)
    with TestClient(
        web.create_app(Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")),
        base_url="http://localhost",
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        chat = client.post("/api/conversations", headers=headers, json=request()).json()
        response = client.post(
            "/api/chat", headers=headers,
            json=request(conversation_id=chat["id"], compact_context=True),
        )
        assert response.status_code == 200
        saved = client.get(f"/api/conversations/{chat['id']}", headers=headers).json()
        turn = saved["turns"][0]
        assert turn["request"]["compact_context"]
        assert turn["result"]["context_usage"] == response.json()["result"]["context_usage"]


def test_chat_cannot_move_history_to_another_provider_or_bypass_consent(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "Agent", lambda *args: pytest.fail("Unauthorized model access"))
    with TestClient(
        web.create_app(Settings(history_db_path=tmp_path / "history.sqlite3")),
        base_url="http://localhost",
    ) as client:
        assert client.get("/api/conversations").status_code == 403
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        local = client.post("/api/conversations", headers=headers, json=request()).json()
        assert (
            client.post(
                "/api/chat",
                headers=headers,
                json=request(conversation_id=local["id"], provider="remote", consent_remote=True),
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/conversations", headers=headers, json=request(provider="remote")
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/chat", json=request(conversation_id=local["id"]),
            ).status_code
            == 403
        )
        remote = History(tmp_path / "history.sqlite3", recover_pending=False).create(
            ResearchRequest(**request(provider="remote"))
        )
        assert (
            client.post(
                "/api/chat", headers=headers, json=request(conversation_id=remote["id"]),
            ).status_code
            == 409
        )
        assert (
            client.get(f"/api/conversations/{local['id']}", headers=headers).json()["turns"] == []
        )


def test_switching_models_preserves_history_and_persists_selection(monkeypatch, tmp_path):
    seen = []

    class FakeAgent:
        def __init__(self, settings):
            pass

        def run(self, body, history, **kwargs):
            seen.append((body.model, history))
            return result()

    monkeypatch.setattr(web, "Agent", FakeAgent)
    settings = Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")
    with TestClient(web.create_app(settings), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        chat = client.post(
            "/api/conversations", headers=headers, json=request(model="deepseek-r1:14b")
        ).json()
        path = f"/api/conversations/{chat['id']}"
        assert client.post(
            "/api/chat", headers=headers,
            json=request(conversation_id=chat["id"], model="deepseek-r1:14b"),
        ).status_code == 200
        original = client.get(path, headers=headers).json()["turns"][0]
        response = client.put(
            "/api/settings", headers=headers, json={"model": "qwen3:4b"}
        )
        assert response.status_code == 200
        assert response.json()["model"]["model"] == "qwen3:4b"
        assert client.post(
            "/api/chat", headers=headers,
            json=request(conversation_id=chat["id"], model="qwen3:4b", question="What about risk?"),
        ).status_code == 200
        saved = client.get(path, headers=headers).json()
        assert saved["id"] == chat["id"]
        assert saved["title"] == chat["title"]
        assert saved["context_after_turn"] == 0
        assert saved["model"] == "qwen3:4b"
        assert saved["turns"][0] == original
        assert saved["turns"][1]["request"]["model"] == "qwen3:4b"
        assert len(saved["turns"]) == 2
        assert seen[0] == ("deepseek-r1:14b", [])
        assert seen[1] == ("qwen3:4b", [original])

    with TestClient(web.create_app(settings), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        assert client.get(path, headers=headers).json() == saved
        assert client.get("/api/settings", headers=headers).json()["model"]["model"] == "qwen3:4b"


def test_model_change_and_new_turn_are_atomic(monkeypatch, tmp_path):
    store = History(tmp_path / "history.sqlite3")
    body = ResearchRequest(**request(model="deepseek-r1:14b"))
    chat = store.create(body)
    store.finish(store.append(chat["id"], body), result=result())
    original = store.get(chat["id"])
    encode = store.encode

    def fail_request_write(value, scope):
        if scope.startswith("turns:"):
            raise RuntimeError("Simulated request encryption failure")
        return encode(value, scope)

    monkeypatch.setattr(store, "encode", fail_request_write)
    with pytest.raises(RuntimeError, match="request encryption failure"):
        store.append(chat["id"], ResearchRequest(**request(model="qwen3:4b")))
    assert store.get(chat["id"]) == original


def test_unexpected_reply_failure_is_not_left_pending(monkeypatch, tmp_path):
    class BrokenAgent:
        def __init__(self, settings):
            pass

        def run(self, body, history, progress=None, control=None, **kwargs):
            raise RuntimeError("private exception details")

    monkeypatch.setattr(web, "Agent", BrokenAgent)
    with TestClient(
        web.create_app(Settings(history_db_path=tmp_path / "history.sqlite3")),
        base_url="http://localhost",
        raise_server_exceptions=False,
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        chat = client.post("/api/conversations", headers=headers, json=request()).json()
        assert (
            client.post(
                "/api/chat", headers=headers, json=request(conversation_id=chat["id"])
            ).status_code
            == 500
        )
        saved = client.get(f"/api/conversations/{chat['id']}", headers=headers).json()
        assert saved["turns"][0]["status"] == "failed"
        assert "unexpectedly" in saved["turns"][0]["error"]
        assert "private" not in saved["turns"][0]["error"]


def test_agent_replays_history_but_keeps_past_citations_separate(monkeypatch):
    seen = []
    replies = iter(
        [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "q",
                        "type": "function",
                        "function": {"name": "yahoo_quote", "arguments": '{"symbol":"VTI"}'},
                    }
                ],
            },
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "r",
                        "type": "function",
                        "function": {
                            "name": "submit_report",
                            "arguments": json.dumps(result()["report"]),
                        },
                    }
                ],
            },
        ]
    )

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            seen.append(list(messages))
            return next(replies)

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    previous = result()
    previous["report"]["suggestions"] = [
        {
            "symbol": "VTI",
            "action": "research",
            "rationale": "Compare",
            "risks": ["Market risk"],
            "source_ids": ["s1_1"],
        }
    ]
    turn = {"id": 1, "created_at": "2026-11-08", "request": request(), "result": previous}
    answer = agent.AgentOrchestrator(Settings()).run(
        ResearchRequest(**request(question="What about risk?")), history=[turn]
    )
    assert seen[0][1]["content"] == "Compare VTI and BND"
    assert "historical_1_s1_1" in seen[0][2]["content"]
    assert json.loads(seen[0][3]["content"])["question"] == "What about risk?"
    assert set(answer["evidence"]) == {"s1_1"}


def test_history_context_budget_omissions_are_explicit(monkeypatch):
    seen = []

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            seen.extend(messages)
            raise ValueError("stop after inspecting context")

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    prior = result()
    prior["report"]["summary"] = "x" * (HISTORY_CHAR_BUDGET + 1)
    with pytest.raises(ValueError, match="stop"):
        agent.AgentOrchestrator(Settings()).run(
            ResearchRequest(**request()),
            history=[{"id": 1, "created_at": "2026-11-08", "request": request(), "result": prior}],
        )
    assert any("outside this request's context budget" in message["content"] for message in seen)
    assert sum(len(message["content"]) for message in seen) < HISTORY_CHAR_BUDGET
