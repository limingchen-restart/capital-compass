import json
from datetime import UTC, date, datetime

import pytest

from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import ResearchRequest
from capital_compass.data.finance import FinanceStore, FinancialRecords, RecordsUpdate
from capital_compass.data.history import History
from capital_compass.runtime.checkpoint_store import CheckpointStore
from capital_compass.runtime.context_manager import ContextManager
from capital_compass.runtime.execution_state import ExecutionConfig, ExecutionState
from capital_compass.runtime.planner import Planner
from capital_compass.runtime.skill_manager import SkillManager
from capital_compass.runtime.tool_executor import ToolExecutor
from capital_compass.services.financial_tools import FinancialTools


def make_state(settings):
    return ExecutionState(
        request=ResearchRequest(model="test", question="Research VTI"),
        structured_tools=True,
        config=ExecutionConfig(**{
            field: getattr(settings, field) for field in ExecutionConfig.model_fields
        }),
    )


def call(name, raw):
    return {"id": "call", "type": "function",
            "function": {"name": name, "arguments": json.dumps(raw)}}


def components(tmp_path):
    settings = Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")
    financial = FinancialTools(FinanceStore(History(settings.history_db_path)), settings)
    skills = SkillManager()
    return settings, financial, skills, ToolExecutor(settings, financial, skills)


def test_planner_decides_and_records_model_calls_without_executing_tools(tmp_path, monkeypatch):
    settings, financial, _, executor = components(tmp_path)
    state = make_state(settings)
    context = ContextManager.for_execution(
        "Read-only test", [], settings.context_window_tokens, settings.max_output_tokens,
        state, datetime.now(UTC),
    )
    calls = [call("yahoo_quote", {"symbol": "VTI"})]
    dispatched = []
    class Model:
        context_window_tokens = 16384
        def complete(self, model, messages, tools, **kwargs):
            dispatched.append(model)
            return {"tool_calls": calls, "content": None, "thinking": "Hidden model reasoning"}
    planner = Planner(settings, state.request, Model())
    checkpoints = CheckpointStore()
    saved = []
    def persist(phase):
        state.phase = phase
        state.context = context.snapshot()
        checkpoints.checkpoint(state, lambda item: saved.append(item.model_copy(deep=True)))
    monkeypatch.setattr(financial.market, "quote", lambda _: pytest.fail("Tool executed by planner"))
    monkeypatch.setattr(
        "capital_compass.runtime.tool_executor.tools.quote",
        lambda _: pytest.fail("Tool executed by planner"),
    )
    result = planner.decide_next_action(
        0, executor.definitions(state), state, context, checkpoints.state_manager,
        persist, lambda *_: None,
    )
    assert result == calls
    assert dispatched == ["test"]
    assert state.steps_used == 1
    assert not state.evidence and not state.pending_calls
    assert [(record.kind, record.status) for record in state.records] == [("model", "completed")]
    assert "Hidden model reasoning" not in json.dumps(state.records[0].result)
    assert "thinking" not in context.messages[-1]
    assert saved[-1].phase == "model_pending"


def test_skill_discovery_and_loading_do_not_read_finances_or_call_models(tmp_path):
    settings, financial, skills, _ = components(tmp_path)
    state = make_state(settings)
    assert {item["name"] for item in skills.catalog()} == {
        "financial-profile", "portfolio-analysis", "investment-research",
        "buy-sell-advisor", "retirement-planning", "financial-news",
    }
    result = skills.load({"skill": "financial-profile"}, state, financial.tools)
    assert result["version"] == "1"
    assert result["instructions"]
    assert result["tools"] == []
    assert skills.versions(state.loaded_skills) == {"financial-profile": "1"}
    assert not settings.history_db_path.exists()
    assert not state.evidence and not state.records


def test_checkpoint_lifecycle_is_separate_from_sqlite_persistence(tmp_path):
    settings, _, _, _ = components(tmp_path)
    state = make_state(settings)
    store = CheckpointStore(History(settings.history_db_path))
    lifecycle = store.state_manager
    record = lifecycle.start_step(
        state, kind="tool", name="yahoo_quote", iteration=1, logical_key="quote",
    )
    lifecycle.finish_step(state, record, result={"close": 100})
    lifecycle.transition(state, "failed")
    saved = []
    store.checkpoint(state, lambda item: saved.append(item.model_copy(deep=True)))
    assert saved[-1].records[0].status == "completed"
    assert saved[-1].checkpoint_sequence == 1
    assert saved[-1].status == "failed"
    assert not settings.history_db_path.exists()
    assert store.read_state(state.model_dump_json()) == state


def test_invalid_read_plan_is_rejected_before_market_dispatch(tmp_path, monkeypatch):
    settings, financial, skills, executor = components(tmp_path)
    state = make_state(settings)
    skills.load({"skill": "investment-research"}, state, financial.tools)
    context = ContextManager("Read-only", [], 16384, 4096)
    monkeypatch.setattr(
        financial.market, "fundamentals", lambda _: pytest.fail("Invalid DAG dispatched"),
    )
    result = executor.execute(
        call("execute_read_plan", {"steps": [
            {"id": "a", "tool": "get_company_fundamentals", "arguments": {"symbol": "VTI"},
             "depends_on": ["b"]},
            {"id": "b", "tool": "get_company_fundamentals", "arguments": {"symbol": "VTI"},
             "depends_on": ["a"]},
        ]}),
        executor.definitions(state), "s1_1", state, context, lambda *_: None,
    )
    assert result.kind == "error"
    assert "cycle" in result.result["error"]
    assert not state.market_tool_attempted and not state.evidence
    assert state.tool_errors
    assert not settings.history_db_path.exists()


def test_tool_executor_returns_typed_clarification_without_journaling_or_model_calls(tmp_path):
    settings, _, _, executor = components(tmp_path)
    state = make_state(settings)
    context = ContextManager("Read-only", [], 16384, 4096)
    result = executor.execute(
        call("ask_user", {"question": "What is your cost basis?", "missing_fields": ["cost_basis"]}),
        executor.definitions(state), "s1_1", state, context, lambda *_: None,
    )
    assert result.kind == "clarification"
    assert result.result["missing_fields"] == ["cost_basis"]
    assert state.result is None
    assert not settings.history_db_path.exists()


@pytest.mark.parametrize("manual,broker", [(False, False), (True, False), (False, True), (True, True)])
def test_core_data_tools_and_context_manifest_follow_per_message_approval(tmp_path, manual, broker):
    settings, _, _, executor = components(tmp_path)
    state = make_state(settings)
    state.request = state.request.model_copy(update={
        "include_financial_data": manual, "include_portfolio": broker,
    })
    names = {tool["function"]["name"] for tool in executor.definitions(state)}
    assert ("get_financial_context" in names) == manual
    assert ("get_broker_holdings" in names) == broker
    assert "get_financial_profile" not in names
    assert "calculate_portfolio" not in names
    context = ContextManager.for_execution(
        "Read-only", [], 16384, 4096, state, datetime.now(UTC),
    )
    access = json.loads(context.messages[-1]["content"])["financial_data_access"]
    assert access["manual_records"]["authorized"] == manual
    assert access["manual_records"]["tool"] == ("get_financial_context" if manual else None)
    assert access["broker_holdings"]["authorized"] == broker
    assert access["broker_holdings"]["source_id"] == ("portfolio" if broker else None)
    assert not settings.history_db_path.exists()


@pytest.mark.parametrize("records", ["missing", "empty", "failure"])
def test_clarification_requires_approved_context_attempt_but_allows_missing_data(
    tmp_path, monkeypatch, records,
):
    settings, financial, _, executor = components(tmp_path)
    state = make_state(settings)
    state.request = state.request.model_copy(update={"include_financial_data": True})
    context = ContextManager("Read-only", [], 16384, 4096)
    clarification = call("ask_user", {
        "question": "Which financial goals are still missing?",
        "missing_fields": ["financial_goals"],
    })
    result = executor.execute(
        clarification, executor.definitions(state), "s1_1", state, context, lambda *_: None,
    )
    assert result.kind == "error"
    assert "get_financial_context" in result.result["error"]
    assert not state.financial_context_attempted
    assert not settings.history_db_path.exists()
    if records == "empty":
        financial.store.save_records(RecordsUpdate(
            records=FinancialRecords(as_of=date(2026, 1, 1)), revision=0, confirmed=True,
        ))
    elif records == "failure":
        def fail():
            raise ValueError("Saved records are unavailable.")
        monkeypatch.setattr(financial.store, "records", fail)
    fetched = executor.execute(
        call("get_financial_context", {}), executor.definitions(state),
        "s2_1", state, context, lambda *_: None,
    )
    assert state.financial_context_attempted
    if records == "empty":
        assert fetched.kind == "observation"
        assert fetched.result["data"]["profile"] is None
        assert fetched.result["data"]["goals"] == fetched.result["data"]["lots"] == []
        assert "transactions" not in fetched.result["data"]
    else:
        assert fetched.kind == "error"
        assert fetched.result["error"]
    result = executor.execute(
        clarification, executor.definitions(state), "s3_1", state, context, lambda *_: None,
    )
    assert result.kind == "clarification"
    restored = ExecutionState.model_validate_json(state.model_dump_json())
    assert restored.financial_context_attempted


def test_core_reads_reject_unapproved_access_without_calling_data_sources(tmp_path, monkeypatch):
    settings, financial, _, executor = components(tmp_path)
    state = make_state(settings)
    context = ContextManager("Read-only", [], 16384, 4096)
    monkeypatch.setattr(financial.store, "records", lambda: pytest.fail("Unapproved manual read"))
    monkeypatch.setattr(executor, "broker_holdings", lambda *args: pytest.fail("Unapproved broker read"))
    for name in ("get_financial_context", "get_broker_holdings"):
        result = executor.execute(
            call(name, {}), executor.definitions(state), "s1_1", state, context, lambda *_: None,
        )
        assert result.kind == "error"
    assert not state.financial_context_attempted
    assert not state.evidence
    assert not settings.history_db_path.exists()


def test_invalid_financial_context_arguments_do_not_bypass_clarification_guard(tmp_path):
    settings, _, _, executor = components(tmp_path)
    state = make_state(settings)
    state.request = state.request.model_copy(update={"include_financial_data": True})
    context = ContextManager("Read-only", [], 16384, 4096)
    result = executor.execute(
        call("get_financial_context", {"unexpected": True}), executor.definitions(state),
        "s1_1", state, context, lambda *_: None,
    )
    assert result.kind == "error"
    assert result.result["error_type"] == "ValidationError"
    assert not state.financial_context_attempted
    assert not settings.history_db_path.exists()


def test_broker_tool_fetches_once_and_reuses_the_approved_snapshot(tmp_path, monkeypatch):
    _, _, _, executor = components(tmp_path)
    state = make_state(executor.settings)
    state.request = state.request.model_copy(update={"include_portfolio": True})
    context = ContextManager("Read-only", [], 16384, 4096)
    snapshot = {"holdings": [{"symbol": "VTI", "quantity": "2"}]}
    reads = []
    monkeypatch.setattr(executor, "broker_holdings", lambda *args, **kwargs: reads.append(1) or snapshot)
    for source in ("s1_1", "s2_1"):
        result = executor.execute(
            call("get_broker_holdings", {}), executor.definitions(state),
            source, state, context, lambda *_: None,
        )
        assert result.kind == "observation"
        assert result.result == {"source_id": "portfolio", "data": snapshot}
    assert reads == [1]
    assert state.evidence == {"portfolio": {"tool": "broker_holdings", "data": snapshot}}
