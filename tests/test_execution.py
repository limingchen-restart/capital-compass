import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from itertools import pairwise
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from capital_compass.api.web import create_app
from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import ResearchRequest
from capital_compass.data.history import ExecutionConflict, History
from capital_compass.runtime import agent_orchestrator as agent
from capital_compass.runtime import planner, tool_executor
from capital_compass.runtime.context_manager import ContextManager
from capital_compass.runtime.execution_state import (
    STALE_EVIDENCE_LIMITATION,
    ExecutionConfig,
    ExecutionError,
    ExecutionState,
)


def action(name, arguments, call_id="call1"):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }


def report(sources=("s1_1",)):
    return {
        "summary": "Research complete",
        "suggestions": [
            {
                "symbol": "VTI",
                "action": "research",
                "rationale": "Compare funds",
                "risks": ["Market risk"],
                "source_ids": list(sources),
            }
        ],
        "limitations": ["Original timestamp applies"],
    }


def body():
    return ResearchRequest(model="test", question="Compare VTI and BND")


def settings(tmp_path, steps=4):
    return Settings(
        _env_file=None, history_db_path=tmp_path / "history.sqlite3", max_agent_steps=steps
    )


def fake_provider(monkeypatch, responses, seen=None):
    class FakeProvider:
        def __init__(self, config, kind):
            self.config = config

        def validate_model(self, model, control=None, *, structured_tools=False):
            if control is not None:
                control.check()

        def complete(self, model, messages, tools, control=None, *, structured_tools=False):
            if seen is not None:
                seen.append((deepcopy(messages), structured_tools, self.config.max_agent_steps))
            response = next(responses)
            if isinstance(response, BaseException):
                raise response
            return response

    monkeypatch.setattr(planner, "Provider", FakeProvider)


def timeout():
    return httpx.ReadTimeout(
        "private timeout", request=httpx.Request("POST", "http://localhost:11434/api/chat")
    )


def test_context_snapshot_roundtrip_preserves_identity_and_compaction():
    context = ContextManager("Safety", [], 16384, 4096, compact=True)
    context.messages.append({"role": "user", "content": "Current question"})
    context.messages.extend(
        [
            action("yahoo_quote", {"symbol": "VTI"}),
            {
                "role": "tool",
                "tool_call_id": "call1",
                "content": json.dumps({"source_id": "s1_1", "data": {"text": "x" * 10000}}),
            },
        ]
    )
    context.fit([])
    snapshot = context.snapshot()
    restored = ContextManager("Unused", [], 16384, 4096, compact=True)
    restored.restore(snapshot)
    assert restored.wire_messages() == context.wire_messages()
    assert restored.notice is restored.messages[snapshot.notice_index]
    assert restored.shortened_messages == 1
    restored.fit([])
    assert restored.shortened_messages == 1
    assert restored.reduced_evidence
    restored.messages[1]["content"] = "Modified in memory"
    assert snapshot.messages[1]["content"] == "Current question"


def test_context_snapshot_restores_history_pair_references_and_rejects_bad_indices():
    history = [{
        "id": 1, "created_at": "2026-11-06",
        "request": {"question": "Older question"},
        "result": {"report": report(), "evidence": {}},
    }]
    context = ContextManager("Safety", history, 16384, 4096, compact=True)
    snapshot = context.snapshot()
    restored = ContextManager("Unused", [], 16384, 4096, compact=True)
    restored.restore(snapshot)
    assert restored.history_pairs[0][0] is restored.messages[1]
    assert restored.history_pairs[0][1] is restored.messages[2]
    assert "historical_1_s1_1" in restored.messages[2]["content"]
    invalid = snapshot.model_copy(update={"notice_index": 999})
    with pytest.raises(ValueError, match="context is invalid"):
        restored.restore(invalid)


def test_response_checkpoint_resumes_tools_without_another_model_call(monkeypatch, tmp_path):
    saved = []
    fake_provider(monkeypatch, iter([action("yahoo_quote", {"symbol": "VTI"})]))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda *args: pytest.fail("Not yet dispatched"))

    def interrupt(state):
        saved.append(state.model_copy(deep=True))
        if state.phase == "tools":
            raise RuntimeError("Simulated crash after response commit")

    with pytest.raises(RuntimeError, match="Simulated crash"):
        agent.AgentOrchestrator(settings(tmp_path)).run(body(), checkpoint=interrupt)
    state = ExecutionState.model_validate_json(saved[-1].model_dump_json())
    assert state.phase == "tools"
    assert state.steps_used == 1
    assert state.next_tool_index == 0
    quotes = []
    monkeypatch.setattr(
        tool_executor.tools,
        "quote",
        lambda symbol: quotes.append(symbol) or {"symbol": symbol, "close": 100},
    )
    seen = []
    fake_provider(monkeypatch, iter([action("submit_report", report())]), seen)
    result = agent.AgentOrchestrator(settings(tmp_path, steps=20)).run(body(), resume=state)
    assert quotes == ["VTI"]
    assert len(seen) == 1
    assert seen[0][2] == 4
    assert result["execution"]["steps_used"] == 2
    assert result["run_id"] == state.run_id
    assert STALE_EVIDENCE_LIMITATION in result["report"]["limitations"]


def test_multi_tool_resume_skips_checkpointed_results_and_keeps_source_ids(monkeypatch, tmp_path):
    first = action("yahoo_quote", {"symbol": "VTI"}, "a")
    first["tool_calls"].extend(action("yahoo_quote", {"symbol": "BND"}, "b")["tool_calls"])
    fake_provider(monkeypatch, iter([first]))
    saved = []
    quotes = []

    def quote(symbol):
        quotes.append(symbol)
        if symbol == "BND":
            raise RuntimeError("Simulated interrupted read-only tool")
        return {"symbol": symbol, "close": 100, "price_as_of": "2026-11-06"}

    monkeypatch.setattr(tool_executor.tools, "quote", quote)
    with pytest.raises(RuntimeError, match="interrupted"):
        agent.AgentOrchestrator(settings(tmp_path)).run(
            body(), checkpoint=lambda state: saved.append(state.model_copy(deep=True))
        )
    state = saved[-1]
    assert state.next_tool_index == 1
    assert set(state.evidence) == {"s1_1"}
    assert state.tool_call_count == 1
    monkeypatch.setattr(
        tool_executor.tools,
        "quote",
        lambda symbol: quotes.append(symbol) or {"symbol": symbol, "close": 50},
    )
    fake_provider(monkeypatch, iter([action("submit_report", report(("s1_1", "s1_2")))]))
    resumed = []
    result = agent.AgentOrchestrator(settings(tmp_path)).run(
        body(), resume=state,
        checkpoint=lambda state: resumed.append(state.model_copy(deep=True)),
    )
    assert quotes == ["VTI", "BND", "BND"]
    assert result["evidence"]["s1_1"]["data"]["price_as_of"] == "2026-11-06"
    assert set(result["evidence"]) == {"s1_1", "s1_2"}
    attempts = [
        record for record in resumed[-1].records if record.logical_key == "tool:1:1"
    ]
    assert [(record.attempt, record.status) for record in attempts] == [
        (1, "interrupted"), (2, "completed"),
    ]


def test_failed_model_call_consumes_budget_and_saved_evidence_is_not_refetched(
    monkeypatch, tmp_path
):
    saved = []
    fake_provider(monkeypatch, iter([action("yahoo_quote", {"symbol": "VTI"}), timeout()]))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"symbol": symbol, "close": 100})
    with pytest.raises(httpx.ReadTimeout):
        agent.AgentOrchestrator(settings(tmp_path)).run(
            body(), checkpoint=lambda state: saved.append(state.model_copy(deep=True))
        )
    state = saved[-1]
    assert state.phase == "model_pending"
    assert state.steps_used == 2
    assert set(state.evidence) == {"s1_1"}
    monkeypatch.setattr(tool_executor.tools, "quote", lambda *args: pytest.fail("Evidence refetched"))
    seen = []
    fake_provider(monkeypatch, iter([action("submit_report", report())]), seen)
    result = agent.AgentOrchestrator(settings(tmp_path, steps=20)).run(body(), resume=state)
    assert result["execution"]["steps_used"] == 3
    assert result["execution"]["max_steps"] == 4
    assert "Resumed execution at" in seen[0][0][0]["content"]
    assert result["execution"]["resumed"]


def test_restart_api_resume_same_turn_and_persisted_status(monkeypatch, tmp_path):
    config = settings(tmp_path)
    fake_provider(monkeypatch, iter([action("yahoo_quote", {"symbol": "VTI"}), timeout()]))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"symbol": symbol, "close": 100})
    with TestClient(create_app(config), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        conversation = client.post(
            "/api/conversations", headers=headers, json=body().model_dump()
        ).json()
        cid = conversation["id"]
        response = client.post(
            "/api/chat", headers=headers, json={**body().model_dump(), "conversation_id": cid}
        )
        assert response.status_code == 502
        turn = client.get(f"/api/conversations/{cid}", headers=headers).json()["turns"][0]
        tid = turn["id"]
        assert turn["execution"]["can_resume"]
        assert turn["execution"]["steps_used"] == 2
        assert "messages" not in json.dumps(turn["execution"])
        assert client.get(f"/api/conversations/{cid}/turns/{tid}/execution").status_code == 403
    fake_provider(monkeypatch, iter([action("submit_report", report())]))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda *args: pytest.fail("Already checkpointed"))
    with TestClient(create_app(config), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        path = f"/api/conversations/{cid}/turns/{tid}/resume"
        assert client.post(path).status_code == 403
        response = client.post(path, headers=headers)
        assert response.status_code == 200
        assert response.json()["turn_id"] == tid
        assert STALE_EVIDENCE_LIMITATION in response.json()["result"]["report"]["limitations"]
        turns = client.get(f"/api/conversations/{cid}", headers=headers).json()["turns"]
        assert len(turns) == 1
        assert turns[0]["status"] == "completed"
        assert not turns[0]["execution"]["can_resume"]
        assert turns[0]["execution"]["resume_count"] == 1
        assert client.post(path, headers=headers).status_code == 409
        assert (
            client.get(
                f"/api/conversations/other/turns/{tid}/execution", headers=headers
            ).status_code
            == 404
        )


def test_crash_recovery_marks_pending_checkpoint_interrupted_and_delete_cascades(
    monkeypatch, tmp_path
):
    config = settings(tmp_path)
    store = History(config.history_db_path)
    conversation = store.create(body())
    tid = store.append(conversation["id"], body())
    fake_provider(monkeypatch, iter([timeout()]))
    with pytest.raises(httpx.ReadTimeout):
        agent.AgentOrchestrator(config).run(body(), checkpoint=lambda state: store.save_execution(tid, state))
    restarted = History(config.history_db_path)
    turn = restarted.get(conversation["id"])["turns"][0]
    assert turn["status"] == "interrupted"
    assert turn["execution"]["can_resume"]
    restarted.delete(conversation["id"])
    with sqlite3.connect(config.history_db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


@pytest.mark.parametrize("final_status", ["stopped", "completed", "exhausted"])
def test_stopped_completed_and_budget_exhausted_cannot_resume(monkeypatch, tmp_path, final_status):
    config = settings(tmp_path, steps=2)
    store = History(config.history_db_path)
    cid = store.create(body())["id"]
    tid = store.append(cid, body())
    fake_provider(monkeypatch, iter([timeout()]))
    with pytest.raises(httpx.ReadTimeout):
        agent.AgentOrchestrator(config).run(body(), checkpoint=lambda state: store.save_execution(tid, state))
    if final_status == "stopped":
        store.stop_execution(tid)
    elif final_status == "completed":
        store.finish(tid, result={"report": report()})
    else:
        # The dispatched final model step consumes the rest of the original budget.
        with sqlite3.connect(config.history_db_path) as db:
            row = db.execute("SELECT state_json FROM executions WHERE turn_id=?", (tid,)).fetchone()
            payload = json.loads(store.decode(row[0], f"executions:{tid}:state"))
            payload["steps_used"] = 2
            db.execute(
                "UPDATE executions SET state_json=? WHERE turn_id=?",
                (store.encode(json.dumps(payload), f"executions:{tid}:state"), tid),
            )
        store.finish(tid, error="No remaining steps")
    assert not store.execution(cid, tid)["can_resume"]
    with pytest.raises(ExecutionConflict):
        store.resume_execution(cid, tid)


def test_checkpoint_storage_failure_aborts_before_model_dispatch(monkeypatch, tmp_path):
    fake_provider(monkeypatch, iter([]))

    def fail(state):
        raise sqlite3.OperationalError("disk unavailable")

    with pytest.raises(sqlite3.Error):
        agent.AgentOrchestrator(settings(tmp_path)).run(body(), checkpoint=fail)


def test_invalid_endpoint_is_rejected_before_it_can_enter_a_checkpoint(monkeypatch, tmp_path):
    saved = []
    config = settings(tmp_path).model_copy(
        update={"ollama_base_url": "http://private:secret@localhost:11434/v1"}
    )
    with pytest.raises(ValueError, match="no credentials"):
        agent.AgentOrchestrator(config).run(
            body(), checkpoint=lambda state: saved.append(state.model_copy(deep=True))
        )
    assert saved == []


def test_tool_checkpoint_write_failure_does_not_dispatch_another_model_step(
    monkeypatch, tmp_path
):
    seen = []
    fake_provider(monkeypatch, iter([action("yahoo_quote", {"symbol": "VTI"})]), seen)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})

    def fail_after_result(state):
        if state.evidence:
            raise sqlite3.OperationalError("disk unavailable")

    with pytest.raises(sqlite3.Error):
        agent.AgentOrchestrator(settings(tmp_path)).run(body(), checkpoint=fail_after_result)
    assert len(seen) == 1


def test_completed_checkpoint_recovers_result_without_reexecuting_model(monkeypatch, tmp_path):
    saved = []
    fake_provider(
        monkeypatch,
        iter([action("yahoo_quote", {"symbol": "VTI"}), action("submit_report", report())]),
    )
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    original = agent.AgentOrchestrator(settings(tmp_path)).run(
        body(), checkpoint=lambda state: saved.append(state.model_copy(deep=True))
    )
    completed = saved[-1]
    assert completed.phase == "completed"
    fake_provider(monkeypatch, iter([]))
    recovered = agent.AgentOrchestrator(settings(tmp_path)).run(body(), resume=completed)
    assert recovered["run_id"] == original["run_id"]
    assert recovered["execution"]["resume_count"] == 1
    assert STALE_EVIDENCE_LIMITATION in recovered["report"]["limitations"]


def test_json_protocol_and_its_repair_counter_survive_resume(monkeypatch, tmp_path):
    saved = []
    seen = []
    fake_provider(
        monkeypatch,
        iter([
            planner.ToolProtocolError("Return JSON actions"),
            timeout(),
        ]),
        seen,
    )
    with pytest.raises(httpx.ReadTimeout):
        agent.AgentOrchestrator(settings(tmp_path, steps=6)).run(
            body(), checkpoint=lambda state: saved.append(state.model_copy(deep=True))
        )
    state = saved[-1]
    assert state.structured_tools
    assert state.protocol_errors == 1
    assert state.steps_used == 2
    fake_provider(monkeypatch, iter([planner.ToolProtocolError("Still invalid")]), seen)
    resumed = []
    with pytest.raises(ValueError, match="could not produce tool actions"):
        agent.AgentOrchestrator(settings(tmp_path)).run(
            body(), resume=state, checkpoint=lambda state: resumed.append(state.model_copy(deep=True))
        )
    assert seen[-1][1] is True
    assert resumed[-1].protocol_errors == 2
    assert not resumed[-1].resumable


def test_resume_reuses_portfolio_without_fetching_it_again(monkeypatch, tmp_path):
    saved = []
    calls = []

    class Broker:
        def __init__(self, config):
            pass

        def holdings(self):
            calls.append("portfolio")
            return {"holdings": [{"symbol": "VTI", "value": 100}], "retrieved_at": "2026-11-06"}

    monkeypatch.setattr(tool_executor, "Broker", Broker)
    request = body().model_copy(update={"include_portfolio": True})
    fake_provider(monkeypatch, iter([action("yahoo_quote", {"symbol": "VTI"}), timeout()]))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    with pytest.raises(httpx.ReadTimeout):
        agent.AgentOrchestrator(settings(tmp_path)).run(
            request, checkpoint=lambda state: saved.append(state.model_copy(deep=True))
        )
    fake_provider(monkeypatch, iter([action("submit_report", report())]))
    result = agent.AgentOrchestrator(settings(tmp_path)).run(request, resume=saved[-1])
    assert calls == ["portfolio"]
    assert result["evidence"]["portfolio"]["data"]["retrieved_at"] == "2026-11-06"
    assert STALE_EVIDENCE_LIMITATION in result["report"]["limitations"]


def test_resume_keeps_original_model_after_switching_models(monkeypatch, tmp_path):
    config = settings(tmp_path)
    original = body().model_copy(update={"model": "deepseek-r1:14b"})
    fake_provider(
        monkeypatch,
        iter([
            timeout(),
            action("yahoo_quote", {"symbol": "VTI"}),
            action("submit_report", report()),
            action("yahoo_quote", {"symbol": "VTI"}),
            action("submit_report", report(("s2_1",))),
        ]),
    )
    models = []
    complete = planner.Provider.complete

    def record_model(self, model, *args, **kwargs):
        models.append(model)
        return complete(self, model, *args, **kwargs)

    monkeypatch.setattr(planner.Provider, "complete", record_model)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    with TestClient(create_app(config), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        cid = client.post(
            "/api/conversations", headers=headers, json=original.model_dump()
        ).json()["id"]
        path = f"/api/conversations/{cid}"
        assert client.post(
            "/api/chat", headers=headers,
            json={**original.model_dump(), "conversation_id": cid},
        ).status_code == 502
        interrupted = client.get(path, headers=headers).json()["turns"][0]
        assert interrupted["execution"]["can_resume"]
        assert client.put(
            "/api/settings", headers=headers, json={"model": "qwen3:4b"}
        ).status_code == 200
        assert client.post(
            "/api/chat", headers=headers,
            json={**original.model_dump(), "model": "qwen3:4b", "conversation_id": cid},
        ).status_code == 200
        assert client.post(
            f"{path}/turns/{interrupted['id']}/resume", headers=headers,
        ).status_code == 200
        saved = client.get(path, headers=headers).json()
        assert len(saved["turns"]) == 2
        assert saved["model"] == "qwen3:4b"
        assert saved["turns"][0]["request"]["model"] == "deepseek-r1:14b"
        assert saved["turns"][0]["status"] == "completed"
        assert saved["turns"][0]["result"]["run_id"] == interrupted["execution"]["run_id"]
        assert saved["turns"][1]["request"]["model"] == "qwen3:4b"
        assert client.get("/api/settings", headers=headers).json()["model"]["model"] == "qwen3:4b"
    assert models == [
        "deepseek-r1:14b", "qwen3:4b", "qwen3:4b", "deepseek-r1:14b", "deepseek-r1:14b",
    ]


def test_resume_is_serialized_and_stop_remains_durable_after_worker_error(monkeypatch, tmp_path):
    config = settings(tmp_path)
    fake_provider(monkeypatch, iter([timeout()]))
    with TestClient(create_app(config), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        cid = client.post(
            "/api/conversations", headers=headers, json=body().model_dump()
        ).json()["id"]
        response = client.post(
            "/api/chat", headers=headers, json={**body().model_dump(), "conversation_id": cid}
        )
        assert response.status_code == 502
        tid = client.get(f"/api/conversations/{cid}", headers=headers).json()["turns"][0]["id"]
        entered, release = Event(), Event()

        class BlockingProvider:
            def __init__(self, config, kind):
                pass

            def validate_model(self, model, control=None, *, structured_tools=False):
                pass

            def complete(self, model, messages, tools, control=None, *, structured_tools=False):
                entered.set()
                assert release.wait(5)
                raise timeout()

        monkeypatch.setattr(planner, "Provider", BlockingProvider)
        path = f"/api/conversations/{cid}/turns/{tid}/resume"
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(client.post, path, headers=headers)
            try:
                assert entered.wait(5)
                assert client.post(path, headers=headers).status_code == 409
                stop = client.post(
                    f"/api/conversations/{cid}/stop", headers=headers, json={"turn_id": tid}
                )
                assert stop.status_code == 200
                turn = client.get(f"/api/conversations/{cid}", headers=headers).json()["turns"][0]
                assert turn["status"] == "stopped"
                assert not turn["execution"]["can_resume"]
            finally:
                release.set()
            response = running.result(timeout=5)
            assert response.status_code == 200
            assert response.json()["status"] == "stopped"
        assert client.post(path, headers=headers).status_code == 409
    restarted = History(config.history_db_path)
    assert restarted.get(cid)["turns"][0]["status"] == "stopped"
    restarted.finish(tid, error="A late worker failure must not undo Stop")
    assert restarted.get(cid)["turns"][0]["status"] == "stopped"


def test_final_step_pending_actions_can_finish_but_no_extra_model_step_is_granted(
    monkeypatch, tmp_path
):
    saved = []
    fake_provider(monkeypatch, iter([action("yahoo_quote", {"symbol": "VTI"}), action(
        "submit_report", report()
    )]))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})

    def interrupt(state):
        saved.append(state.model_copy(deep=True))
        if state.phase == "tools" and state.steps_used == 2:
            raise RuntimeError("Crash with final report action pending")

    with pytest.raises(RuntimeError):
        agent.AgentOrchestrator(settings(tmp_path, steps=2)).run(body(), checkpoint=interrupt)
    state = saved[-1]
    assert state.steps_used == 2
    assert state.resumable
    fake_provider(monkeypatch, iter([]))
    result = agent.AgentOrchestrator(settings(tmp_path)).run(body(), resume=state)
    assert result["execution"]["steps_used"] == 2
    assert result["execution"]["max_steps"] == 2


def test_stopped_checkpoint_cannot_be_overwritten_by_late_saves(monkeypatch, tmp_path):
    config = settings(tmp_path)
    store = History(config.history_db_path)
    cid = store.create(body())["id"]
    tid = store.append(cid, body())
    saved = []
    fake_provider(monkeypatch, iter([timeout()]))
    with pytest.raises(httpx.ReadTimeout):
        agent.AgentOrchestrator(config).run(
            body(), checkpoint=lambda state: (
                saved.append(state.model_copy(deep=True)), store.save_execution(tid, state)
            )
        )
    store.stop_execution(tid)
    with pytest.raises(ExecutionConflict, match="no longer active"):
        store.save_execution(tid, saved[-1])
    assert store.get(cid)["turns"][0]["status"] == "stopped"


def test_incompatible_checkpoint_version_fails_without_exposing_private_payload(
    monkeypatch, tmp_path
):
    config = settings(tmp_path)
    store = History(config.history_db_path)
    cid = store.create(body())["id"]
    tid = store.append(cid, body())
    fake_provider(monkeypatch, iter([timeout()]))
    with pytest.raises(httpx.ReadTimeout):
        agent.AgentOrchestrator(config).run(body(), checkpoint=lambda state: store.save_execution(tid, state))
    store.finish(tid, error="Interrupted")
    with sqlite3.connect(config.history_db_path) as db:
        row = db.execute("SELECT state_json FROM executions WHERE turn_id=?", (tid,)).fetchone()
        payload = json.loads(store.decode(row[0], f"executions:{tid}:state"))
        payload["version"] = 999
        payload["private"] = "private financial payload"
        db.execute(
            "UPDATE executions SET state_json=? WHERE turn_id=?",
            (store.encode(json.dumps(payload), f"executions:{tid}:state"), tid),
        )
    with pytest.raises(ValueError, match="invalid or incompatible") as error:
        store.resume_execution(cid, tid)
    assert "private" not in str(error.value)


def managed_execution(tmp_path):
    config = settings(tmp_path)
    store = History(config.history_db_path)
    cid = store.create(body())["id"]
    tid = store.append(cid, body())
    state = ExecutionState(
        request=body(),
        config=ExecutionConfig(**{
            field: getattr(config, field) for field in ExecutionConfig.model_fields
        }),
    )
    return store, cid, tid, state


def test_plan_versions_and_model_tool_records_follow_actual_dispatch(monkeypatch, tmp_path):
    saved = []
    fake_provider(monkeypatch, iter([
        {"content": "Private prose", "thinking": "Private reasoning"},
        action("yahoo_quote", {"symbol": "VTI"}),
        action("submit_report", report(("s2_1",))),
    ]))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"symbol": symbol, "close": 100})
    config = settings(tmp_path, steps=3)
    legacy = ExecutionState(
        request=body(),
        config=ExecutionConfig(**{
            field: getattr(config, field) for field in ExecutionConfig.model_fields
        }),
    )
    result = agent.AgentOrchestrator(config).run(
        body(), resume=legacy, checkpoint=lambda state: saved.append(state.model_copy(deep=True))
    )
    state = saved[-1]
    assert state.status == "completed"
    assert [plan.version for plan in state.plans] == [1, 2, 3]
    assert [plan.reason for plan in state.plans] == [
        "initial_harness_plan", "native_tool_protocol_failed", "final_report_iteration",
    ]
    assert state.plans[2].tool_protocol == "json"
    assert state.plans[2].report_only
    assert [(record.iteration, record.kind, record.status) for record in state.records] == [
        (1, "model", "failed"),
        (2, "model", "completed"), (2, "tool", "completed"),
        (3, "model", "completed"), (3, "tool", "completed"),
    ]
    assert [record.plan_version for record in state.records] == [1, 2, 2, 3, 3]
    assert state.records[2].result["data"]["close"] == 100
    assert state.records[-1].result["report"] == result["report"]
    assert state.errors[0].step_id == state.records[0].id
    assert "Private" not in json.dumps([record.model_dump() for record in state.records])
    assert state.plans[:1] == saved[0].plans
    assert all(
        later.checkpoint_sequence > earlier.checkpoint_sequence
        for earlier, later in pairwise(saved)
    )


def test_context_retry_records_distinct_attempts_without_spending_another_iteration(
    monkeypatch, tmp_path
):
    response = httpx.Response(
        400, json={"error": "context length exceeded"},
        request=httpx.Request("POST", "http://localhost:11434/api/chat"),
    )
    rejection = httpx.HTTPStatusError("Context exceeded", request=response.request, response=response)
    fake_provider(monkeypatch, iter([
        rejection, action("yahoo_quote", {"symbol": "VTI"}),
        action("submit_report", report()),
    ]))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    saved = []
    historical_report = report()
    historical_report["summary"] = "Long historical report. " * 300
    agent.AgentOrchestrator(settings(tmp_path)).run(
        body(),
        history=[{
            "id": 1, "created_at": "2026-11-08", "request": {"question": "Compare VTI"},
            "result": {"report": historical_report, "evidence": {}},
        }],
        checkpoint=lambda state: saved.append(state.model_copy(deep=True)),
    )
    records = [record for record in saved[-1].records if record.kind == "model"]
    assert [(record.iteration, record.attempt, record.status) for record in records] == [
        (1, 1, "failed"), (1, 2, "completed"), (2, 1, "completed"),
    ]
    assert records[0].error.error_type == "HTTPStatusError"
    assert saved[-1].steps_used == 2


@pytest.mark.parametrize("change", ["plan", "result", "identity", "errors", "sequence"])
def test_manager_rejects_rewriting_saved_history(tmp_path, change):
    store, cid, tid, state = managed_execution(tmp_path)
    manager = store.executions
    record = manager.state_manager.start_step(
        state, kind="tool", name="yahoo_quote", iteration=1, logical_key="quote"
    )
    manager.state_manager.finish_step(
        state, record, result={"close": 100},
        error=ExecutionError(error_type="Example", message="Saved error"),
    )
    manager.checkpoint(state, lambda state: manager.save(tid, state))
    changed = state.model_copy(deep=True)
    if change == "plan":
        changed.plans[0].reason = "Rewritten"
    elif change == "result":
        changed.records[0].result["close"] = 999
    elif change == "identity":
        changed.records[0].iteration = 2
    elif change == "errors":
        changed.errors.clear()
    if change != "sequence":
        manager.checkpoint(changed)
    with pytest.raises(ExecutionConflict):
        manager.save(tid, changed)
    assert manager.execution(cid, tid, records=True)["records"][0]["result"]["close"] == 100


def test_restart_and_resume_preserve_finished_records_and_retry_unfinished_attempts(tmp_path):
    store, cid, tid, state = managed_execution(tmp_path)
    manager = store.executions
    finished = manager.state_manager.start_step(
        state, kind="model", name="test", iteration=1, logical_key="model:1"
    )
    manager.state_manager.finish_step(state, finished, result={"tool_calls": []})
    unfinished = manager.state_manager.start_step(
        state, kind="tool", name="yahoo_quote", iteration=1, logical_key="tool:1:0"
    )
    manager.checkpoint(state, lambda state: manager.save(tid, state))
    restarted = History(store.path).executions
    records = restarted.execution(cid, tid, records=True)
    assert records["status"] == "interrupted"
    assert [record["status"] for record in records["records"]] == ["completed", "interrupted"]
    recovered = restarted.resume(cid, tid)
    retry = restarted.state_manager.start_step(
        recovered, kind="tool", name="yahoo_quote", iteration=1, logical_key="tool:1:0"
    )
    assert retry.id != unfinished.id
    assert retry.attempt == 2
    assert recovered.records[0] == finished
    restarted.state_manager.finish_step(recovered, retry, result={"close": 100})
    restarted.checkpoint(recovered, lambda state: restarted.save(tid, state))
    assert restarted.execution(cid, tid)["step_states"] == {
        "pending": 0, "running": 0, "completed": 2, "failed": 0,
        "interrupted": 1, "stopped": 0, "skipped": 0,
    }


def test_legacy_checkpoint_adoption_is_stable_and_does_not_invent_steps(tmp_path):
    store, cid, tid, state = managed_execution(tmp_path)
    payload = state.model_dump()
    for field in (
        "status", "plans", "records", "errors", "checkpoint_sequence", "financial_context_attempted",
        "tool_approval", "denied_tool_calls",
    ):
        payload.pop(field)
    payload["request"].pop("allow_tool_approval")
    with store._db() as db:
        db.execute(
            "INSERT INTO executions VALUES(?,?,?)",
            (tid, store.encode(json.dumps(payload), f"executions:{tid}:state"), state.updated_at),
        )
    store.finish(tid, error="Interrupted")
    manager = store.executions
    recovered = manager.resume(cid, tid)
    assert not recovered.financial_context_attempted
    assert recovered.tool_approval is None and recovered.denied_tool_calls == []
    assert recovered.plans[0].reason == "legacy_checkpoint_adoption"
    assert recovered.records == []
    manager.checkpoint(recovered, lambda state: manager.save(tid, state))
    assert manager.execution(cid, tid)["plan_versions"] == 1


def test_manager_resume_rolls_back_status_when_checkpoint_write_fails(monkeypatch, tmp_path):
    store, cid, tid, state = managed_execution(tmp_path)
    manager = store.executions
    manager.checkpoint(state, lambda state: manager.save(tid, state))
    manager.finish(tid, error="Failed")
    before = manager.execution(cid, tid, records=True)

    def fail(*args):
        raise sqlite3.OperationalError("disk unavailable")

    monkeypatch.setattr(manager, "_write", fail)
    with pytest.raises(sqlite3.OperationalError):
        manager.resume(cid, tid)
    assert manager.execution(cid, tid, records=True) == before
    assert store.get(cid)["turns"][0]["status"] == "failed"


def test_completed_execution_cannot_be_overwritten_by_late_stop_or_failure(tmp_path):
    store, cid, tid, state = managed_execution(tmp_path)
    manager = store.executions
    manager.checkpoint(state, lambda state: manager.save(tid, state))
    result = {"report": report()}
    manager.finish(tid, result=result)
    manager.stop(tid)
    manager.finish(tid, error="Late failure")
    turn = store.get(cid)["turns"][0]
    assert turn["status"] == "completed"
    assert turn["result"] == result
    assert manager.execution(cid, tid)["status"] == "completed"


def test_execution_records_endpoint_is_authorized_scoped_and_excludes_context(
    monkeypatch, tmp_path
):
    fake_provider(monkeypatch, iter([
        action("yahoo_quote", {"symbol": "VTI"}), action("submit_report", report()),
    ]))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    with TestClient(create_app(settings(tmp_path)), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        cid = client.post(
            "/api/conversations", headers=headers, json=body().model_dump()
        ).json()["id"]
        response = client.post(
            "/api/chat", headers=headers, json={**body().model_dump(), "conversation_id": cid}
        )
        assert response.status_code == 200
        cid, tid = response.json()["conversation_id"], response.json()["turn_id"]
        path = f"/api/conversations/{cid}/turns/{tid}/execution/records"
        assert client.get(path).status_code == 403
        details = client.get(path, headers=headers).json()
        assert details["status"] == "completed"
        assert len(details["records"]) == 4
        assert details["result"]["report"]["summary"] == "Research complete"
        assert not {"context", "messages", "reasoning", "thinking"} & details.keys()
        assert client.get(
            f"/api/conversations/other/turns/{tid}/execution/records", headers=headers
        ).status_code == 404


def test_successful_report_skips_trailing_tool_records(monkeypatch, tmp_path):
    final = action("submit_report", report(), "report")
    final["tool_calls"].extend(action("yahoo_quote", {"symbol": "BND"}, "unused")["tool_calls"])
    fake_provider(monkeypatch, iter([action("yahoo_quote", {"symbol": "VTI"}), final]))
    quotes, saved = [], []
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: quotes.append(symbol) or {"close": 100})
    agent.AgentOrchestrator(settings(tmp_path)).run(
        body(), checkpoint=lambda state: saved.append(state.model_copy(deep=True))
    )
    assert quotes == ["VTI"]
    assert saved[-1].records[-1].status == "skipped"
    assert saved[-1].records[-1].started_at is None


def test_corrupt_pending_checkpoint_is_reported_without_blocking_other_chats(tmp_path, caplog):
    store, cid, tid, state = managed_execution(tmp_path)
    manager = store.executions
    manager.checkpoint(state, lambda state: manager.save(tid, state))
    with store._db() as db:
        db.execute(
            "UPDATE executions SET state_json=? WHERE turn_id=?",
            (store.encode(
                '{"version":999,"private":"Financial details"}', f"executions:{tid}:state"
             ), tid),
        )
    restarted = History(store.path)
    assert restarted.create(body())["id"] != cid
    assert "Cannot recover invalid execution checkpoint" in caplog.text
    assert "Financial details" not in caplog.text
    with restarted._db() as db:
        row = db.execute("SELECT status,error FROM turns WHERE id=?", (tid,)).fetchone()
        assert row["status"] == "failed"
        assert "invalid or incompatible" in restarted.decode(row["error"], f"turns:{tid}:error")
    with pytest.raises(ValueError, match="invalid or incompatible"):
        restarted.executions.resume(cid, tid)
    restarted.delete(cid)
