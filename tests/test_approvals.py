import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from test_execution import action, fake_provider, report
from test_finance import fake_model, price, skill_report, snapshot
from typer.testing import CliRunner

from capital_compass import cli
from capital_compass.api.web import create_app
from capital_compass.configuration.config import Settings
from capital_compass.data.finance import FinanceStore, FinancialRecords
from capital_compass.data.history import History
from capital_compass.integrations.brokers import Broker
from capital_compass.runtime import tool_executor
from capital_compass.services import calculations, financial_tools


@pytest.fixture
def approval_client(tmp_path):
    config = Settings(
        _env_file=None, history_db_path=tmp_path / "approvals.sqlite3", max_agent_steps=6,
    )
    with TestClient(create_app(config), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        yield client, headers, config


def start(client, headers, **options):
    body = {"model": "test", "question": "Get my financial information using tools.", **options}
    cid = client.post("/api/conversations", headers=headers, json=body).json()["id"]
    response = client.post("/api/chat", headers=headers, json={**body, "conversation_id": cid})
    assert response.status_code == 200, response.text
    return cid, response.json()


def decide(client, headers, cid, paused, approved=True, approval_id=None):
    return client.post(
        f"/api/conversations/{cid}/turns/{paused['turn_id']}/approval",
        headers=headers,
        json={"approval_id": approval_id or paused["approval"]["id"], "approved": approved},
    )


def spy_records(monkeypatch):
    reads = []
    records = FinancialRecords.model_validate(snapshot())
    monkeypatch.setattr(FinanceStore, "records", lambda self: reads.append(1) or records)
    return reads


def test_private_call_pauses_before_read_and_continues_original_model(approval_client, monkeypatch):
    client, headers, config = approval_client
    captured, contexts = [], []
    fake_model(monkeypatch, [
        action("get_financial_context", {}),
        action("submit_report", skill_report("s1_1")),
    ], captured, contexts)
    reads = spy_records(monkeypatch)
    cid, paused = start(client, headers)
    assert paused["status"] == "waiting_approval" and paused["result"] is None
    assert reads == []
    names = {tool["function"]["name"] for tool in captured[0]}
    assert {"get_financial_context", "get_broker_holdings", "web_search"} <= names
    turn = client.get(f"/api/conversations/{cid}", headers=headers).json()["turns"][0]
    assert turn["status"] == "waiting_approval" and turn["result"] is None
    assert turn["execution"]["steps_used"] == 1
    assert turn["execution"]["can_approve"] and not turn["execution"]["can_resume"]
    assert turn["request"]["include_financial_data"] is False
    assert client.post(
        f"/api/conversations/{cid}/turns/{paused['turn_id']}/resume", headers=headers,
    ).status_code == 409
    assert client.post("/api/chat", headers=headers, json={
        "model": "changed", "question": "Another message", "conversation_id": cid,
    }).status_code == 409
    assert client.get(f"/api/conversations/{cid}/activity", headers=headers).json()[
        "status"
    ] == "waiting_approval"
    response = decide(client, headers, cid, paused)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert reads == [1]
    assert result["run_id"] == turn["execution"]["run_id"]
    assert result["execution"]["steps_used"] == 2
    assert result["evidence"]["s1_1"]["data"]["profile"]["monthly_income"] == "5000"
    assert "transactions" not in result["evidence"]["s1_1"]["data"]
    assert len(captured) == 2
    assert any(message["role"] == "tool" for message in contexts[1])
    assert decide(client, headers, cid, paused).status_code == 409
    assert config.history_db_path.exists()


def test_each_call_requires_its_own_approval_and_stale_decisions_fail(approval_client, monkeypatch):
    client, headers, _ = approval_client
    first = action("yahoo_quote", {"symbol": "VTI"}, "public")
    first["tool_calls"] += action("get_financial_context", {}, "private1")["tool_calls"]
    first["tool_calls"] += action("get_financial_context", {}, "private2")["tool_calls"]
    fake_provider(monkeypatch, iter([first, action("submit_report", skill_report("s1_2"))]))
    reads, public = spy_records(monkeypatch), []
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: public.append(symbol) or price())
    cid, paused = start(client, headers)
    assert reads == [] and public == ["VTI"]
    assert decide(client, {}, cid, paused).status_code == 403
    assert decide(client, headers, cid, paused, approval_id="stale").status_code == 409
    assert decide(client, headers, cid, paused, approved="true").status_code == 422
    response = decide(client, headers, cid, paused)
    assert response.status_code == 200, response.text
    second = response.json()
    assert second["status"] == "waiting_approval"
    assert second["approval"]["id"] != paused["approval"]["id"]
    assert second["approval"]["call"]["id"] == "private2"
    assert reads == [1] and public == ["VTI"]
    assert decide(client, headers, cid, paused).status_code == 409
    state = client.get(
        f"/api/conversations/{cid}/turns/{paused['turn_id']}/execution", headers=headers,
    ).json()
    assert state["steps_used"] == 1 and state["pending_tool_calls"] == 1
    assert decide(client, headers, cid, second).status_code == 200
    assert reads == [1, 1] and public == ["VTI"]


def test_search_denial_is_sent_to_model_for_replanning(approval_client, monkeypatch):
    client, headers, _ = approval_client
    seen = []
    fake_provider(monkeypatch, iter([
        action("web_search", {"symbol": "VTI", "topic": "risks"}),
        action("yahoo_quote", {"symbol": "VTI"}, "quote"),
        action("submit_report", report(("s2_1",))),
    ]), seen)
    monkeypatch.setattr(tool_executor.tools, "search", lambda *args: pytest.fail("Denied search ran"))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: price())
    cid, paused = start(client, headers)
    assert paused["approval"]["scopes"] == ["web_search"]
    response = decide(client, headers, cid, paused, False)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["tool_errors"][0]["error"].startswith("User denied")
    assert "s1_1" not in result["evidence"] and "s2_1" in result["evidence"]
    feedback = [json.loads(message["content"]) for message in seen[1][0]
                if message["role"] == "tool"]
    assert feedback[0]["error"].startswith("User denied")


def test_repeated_denied_read_is_blocked_without_another_prompt(approval_client, monkeypatch):
    client, headers, _ = approval_client
    fake_provider(monkeypatch, iter([
        action("get_financial_context", {}, "first"),
        action("get_financial_context", {}, "repeat"),
        action("ask_user", {"question": "Please provide the missing goals.",
                            "missing_fields": ["goals"]}),
    ]))
    reads = spy_records(monkeypatch)
    cid, paused = start(client, headers)
    response = decide(client, headers, cid, paused, False)
    assert response.status_code == 200, response.text
    assert reads == []
    result = response.json()["result"]
    assert len(result["tool_errors"]) == 2
    assert "already denied" in result["tool_errors"][1]["error"]
    assert result["clarification"]["missing_fields"] == ["goals"]


def test_approval_survives_restart(approval_client, monkeypatch):
    client, headers, config = approval_client
    fake_provider(monkeypatch, iter([
        action("get_financial_context", {}),
        action("submit_report", skill_report("s1_1")),
    ]))
    reads = spy_records(monkeypatch)
    cid, paused = start(client, headers)
    with TestClient(create_app(config), base_url="http://localhost") as restarted:
        new_headers = {"X-Session-Token": restarted.get("/api/session").json()["token"]}
        turn = restarted.get(f"/api/conversations/{cid}", headers=new_headers).json()["turns"][0]
        assert turn["status"] == "waiting_approval"
        assert turn["execution"]["approval"]["id"] == paused["approval"]["id"]
        assert reads == []
        response = decide(restarted, new_headers, cid, paused)
        assert response.status_code == 200, response.text
        assert reads == [1]


@pytest.mark.parametrize("operation", ["stop", "clear", "delete"])
def test_waiting_approval_can_be_cancelled_or_invalidated_after_restart(
    approval_client, monkeypatch, operation,
):
    client, headers, config = approval_client
    fake_provider(monkeypatch, iter([action("get_broker_holdings", {})]))
    monkeypatch.setattr(Broker, "holdings", lambda self: pytest.fail("Unapproved broker read"))
    cid, paused = start(client, headers)
    with TestClient(create_app(config), base_url="http://localhost") as restarted:
        new_headers = {"X-Session-Token": restarted.get("/api/session").json()["token"]}
        if operation == "stop":
            response = restarted.post(f"/api/conversations/{cid}/stop", headers=new_headers,
                                      json={"turn_id": paused["turn_id"]})
        elif operation == "clear":
            response = restarted.post(
                f"/api/conversations/{cid}/context/clear", headers=new_headers,
            )
            assert not response.json()["turns"][0]["execution"]["can_approve"]
        else:
            response = restarted.delete(f"/api/conversations/{cid}", headers=new_headers)
        assert response.status_code == 200, response.text
        assert decide(restarted, new_headers, cid, paused).status_code == (
            404 if operation == "delete" else 409
        )


def test_complete_read_plan_is_approved_before_any_step_runs(approval_client, monkeypatch):
    client, headers, _ = approval_client
    calls = []
    reads = spy_records(monkeypatch)
    monkeypatch.setattr(calculations, "retirement", lambda args: calls.append("math") or {})
    fake_provider(monkeypatch, iter([
        action("load_skill", {"skill": "retirement-planning"}),
        action("execute_read_plan", {"steps": [
            {"id": "math", "tool": "calculate_retirement", "arguments": {
                "initial": "1000", "monthly_savings": "100", "years": 1,
                "annual_return": "0", "inflation": "0",
            }},
            {"id": "profile", "tool": "get_financial_profile", "arguments": {},
             "depends_on": ["math"]},
            {"id": "goals", "tool": "get_financial_goals", "arguments": {},
             "depends_on": ["profile"]},
        ]}),
        action("submit_report", skill_report("s2_1")),
    ]))
    cid, paused = start(client, headers)
    assert paused["approval"]["call"]["function"]["name"] == "execute_read_plan"
    assert reads == [] and calls == []
    response = decide(client, headers, cid, paused)
    assert response.status_code == 200, response.text
    assert reads == [1, 1] and calls == ["math"]
    results = response.json()["result"]["evidence"]["s2_1"]["data"]["results"]
    assert set(results) == {"math", "profile", "goals"}


def test_invalid_plan_is_rejected_without_approval_or_side_effects(approval_client, monkeypatch):
    client, headers, _ = approval_client
    reads = spy_records(monkeypatch)
    contexts = []
    fake_model(monkeypatch, [
        action("load_skill", {"skill": "financial-profile"}),
        action("execute_read_plan", {"steps": [
            {"id": "profile", "tool": "get_financial_profile", "arguments": {},
             "depends_on": ["goals"]},
            {"id": "goals", "tool": "get_financial_goals", "arguments": {},
             "depends_on": ["profile"]},
        ]}),
        action("yahoo_quote", {"symbol": "VTI"}),
        action("submit_report", skill_report("s3_1")),
    ], [], contexts)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: price())
    _, completed = start(client, headers)
    assert reads == []
    assert "cycle" in completed["result"]["tool_errors"][0]["error"]
    assert any("cycle" in message.get("content", "") for message in contexts[2])


def test_personalized_report_uses_approved_evidence_without_new_private_read(
    approval_client, monkeypatch,
):
    client, headers, _ = approval_client
    reads = spy_records(monkeypatch)
    monkeypatch.setattr(financial_tools.YahooProvider, "quote", lambda self, symbol: price())
    final = skill_report("s2_1")
    final["suggestions"] = [{
        "symbol": "VTI", "action": "consider_sell", "rationale": "Review allocation.",
        "risks": ["Market risk"], "source_ids": ["s2_1"],
    }]
    fake_provider(monkeypatch, iter([
        action("load_skill", {"skill": "buy-sell-advisor"}),
        action("execute_read_plan", {"steps": [
            {"id": "context", "tool": "get_financial_context", "arguments": {}},
            {"id": "portfolio", "tool": "calculate_portfolio", "arguments": {},
             "depends_on": ["context"]},
        ]}),
        action("submit_report", final),
    ]))
    cid, paused = start(client, headers)
    assert reads == []
    response = decide(client, headers, cid, paused)
    assert response.status_code == 200, response.text
    assert reads == [1, 1]
    assert response.json()["result"]["report"]["suggestions"][0]["action"] == "consider_sell"


def test_concurrent_decision_does_not_execute_twice(approval_client, monkeypatch):
    client, headers, _ = approval_client
    entered, release = Event(), Event()
    reads = []
    def holdings(self):
        reads.append(1)
        entered.set()
        assert release.wait(5)
        return {"holdings": []}
    monkeypatch.setattr(Broker, "holdings", holdings)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: price())
    fake_provider(monkeypatch, iter([
        action("get_broker_holdings", {}),
        action("yahoo_quote", {"symbol": "VTI"}),
        action("submit_report", report(("portfolio", "s2_1"))),
    ]))
    cid, paused = start(client, headers)
    assert reads == []
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(decide, client, headers, cid, paused)
        try:
            assert entered.wait(5)
            assert decide(client, headers, cid, paused).status_code == 409
        finally:
            release.set()
        response = running.result(timeout=10)
    assert response.status_code == 200, response.text
    assert reads == [1]


def test_single_request_endpoint_rejects_nonrecoverable_approval_mode(approval_client):
    client, headers, _ = approval_client
    response = client.post("/api/research", headers=headers, json={
        "model": "test", "question": "Read my goals.", "allow_tool_approval": True,
    })
    assert response.status_code == 400
    assert "persisted /api/chat" in response.json()["detail"]


@pytest.mark.parametrize("approved", [True, False])
def test_cli_can_approve_or_deny_exact_calls(monkeypatch, approved):
    reads = spy_records(monkeypatch)
    final = action("submit_report", skill_report("s1_1")) if approved else action(
        "ask_user", {"question": "Provide goals if you wish.", "missing_fields": ["goals"]},
    )
    fake_provider(monkeypatch, iter([action("get_financial_context", {}), final]))
    result = CliRunner().invoke(
        cli.app, ["research", "Retrieve saved goals.", "--model", "test", "--tool-approval"],
        input="y\n" if approved else "n\n",
    )
    assert result.exit_code == 0, result.output
    assert "Approve this exact call?" in result.output
    assert reads == ([1] if approved else [])
    assert '"report":' in result.output


def test_failed_approval_write_rolls_back_decision(approval_client, monkeypatch):
    client, headers, config = approval_client
    reads = spy_records(monkeypatch)
    fake_provider(monkeypatch, iter([
        action("get_financial_context", {}), action("submit_report", skill_report("s1_1")),
    ]))
    cid, paused = start(client, headers)
    manager = History(config.history_db_path, recover_pending=False).executions
    before = manager.execution(cid, paused["turn_id"], records=True)
    def fail(*args):
        raise sqlite3.OperationalError("Disk unavailable")
    with monkeypatch.context() as patch:
        patch.setattr(manager, "_write", fail)
        with pytest.raises(sqlite3.OperationalError):
            manager.decide_approval(cid, paused["turn_id"], paused["approval"]["id"], True)
    assert manager.execution(cid, paused["turn_id"], records=True) == before
    assert reads == []
    assert decide(client, headers, cid, paused).status_code == 200
    assert reads == [1]


def test_approval_does_not_extend_exhausted_model_budget(approval_client, monkeypatch):
    _, _, config = approval_client
    captured = []
    reads = spy_records(monkeypatch)
    fake_model(monkeypatch, [
        action("load_skill", {"skill": "financial-profile"}),
        action("get_financial_context", {}),
    ], captured)
    with TestClient(create_app(config.model_copy(update={"max_agent_steps": 2})),
                    base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        cid, paused = start(client, headers)
        assert reads == []
        response = decide(client, headers, cid, paused)
        assert response.status_code == 400
        assert "step limit" in response.json()["detail"]
        assert reads == [1] and len(captured) == 2
        state = client.get(
            f"/api/conversations/{cid}/turns/{paused['turn_id']}/execution", headers=headers,
        ).json()
        assert state["steps_used"] == state["max_steps"] == 2
        assert state["status"] == "failed" and not state["can_resume"]
