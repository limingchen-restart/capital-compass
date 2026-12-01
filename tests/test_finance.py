import json
import sqlite3
from copy import deepcopy
from datetime import date
from decimal import Decimal
from threading import Barrier

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from capital_compass.api.web import create_app
from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import ResearchRequest
from capital_compass.data.finance import (
    CSVImport,
    DecisionOutcome,
    FinanceStore,
    FinancialRecords,
    MonitorSettings,
    RecordsUpdate,
)
from capital_compass.data.history import History
from capital_compass.runtime import agent_orchestrator as agent
from capital_compass.runtime import planner, tool_executor
from capital_compass.runtime.skill_manager import SkillManager
from capital_compass.runtime.tool_executor import (
    ReadExecutor,
    ReadOperation,
    ToolExecutor,
    execute_read,
)
from capital_compass.services import calculations
from capital_compass.services.financial_tools import FinancialTools


def snapshot():
    return {
        "as_of": "2026-01-01",
        "profile": {"currency": "USD", "monthly_income": "5000", "monthly_expenses": "3000",
                    "age": 40, "jurisdiction": "US", "filing_status": "single",
                    "risk_tolerance": "medium", "effective_date": "2026-01-01"},
        "accounts": [{"id": "a1", "name": "Private brokerage", "type": "taxable",
                      "cash": "100", "effective_date": "2026-01-01"}],
        "lots": [{"id": "l1", "account_id": "a1", "symbol": "VTI",
                  "acquisition_date": "2025-01-01", "quantity": "2", "cost_per_share": "80"},
                 {"id": "l2", "account_id": "a1", "symbol": "VTI",
                  "acquisition_date": "2025-06-01", "quantity": "1", "cost_per_share": "90"}],
        "assets": [{"id": "home", "name": "Home", "type": "real_estate", "value": "1000",
                    "effective_date": "2026-01-01"}],
        "liabilities": [{"id": "debt", "name": "Mortgage", "balance": "300",
                         "effective_date": "2026-01-01"}],
        "goals": [{"id": "retire", "name": "Retirement", "target_amount": "50000",
                   "target_date": "2036-01-01", "annual_return": "0.06", "inflation": "0.025",
                   "effective_date": "2026-01-01"}],
        "transactions": [{"id": "t1", "account_id": "a1", "date": "2025-01-01",
                          "type": "buy", "symbol": "VTI", "quantity": "2", "amount": "160"}],
    }


def price(symbol="VTI", close=100):
    return {"symbol": symbol, "close": close, "currency": "USD",
            "price_as_of": "2026-01-01T16:00:00-05:00", "data_quality": "historical"}


@pytest.fixture
def store(tmp_path):
    store = FinanceStore(History(tmp_path / "finance.sqlite3"))
    store.save_records(RecordsUpdate(
        records=FinancialRecords.model_validate(snapshot()), revision=0, confirmed=True,
    ))
    return store


def test_portfolio_decimal_allocation_and_separate_transactions():
    result = calculations.portfolio(FinancialRecords.model_validate(snapshot()), {"VTI": price()})
    assert result["portfolio_value"] == "400"
    assert result["net_worth"] == "1100"
    assert result["positions"][0]["allocation"] == "0.75"
    assert result["positions"][0]["unrealized_gain"] == "50"
    assert result["cash_allocation"] == "0.25"
    assert result["concentration_hhi"] == "0.6250"
    assert result == calculations.portfolio(
        FinancialRecords.model_validate(snapshot()), {"VTI": price()}
    )


def test_missing_basis_is_not_zero_and_tax_requires_clarification():
    data = snapshot()
    data["lots"][0]["cost_per_share"] = None
    records = FinancialRecords.model_validate(data)
    result = calculations.portfolio(records, {"VTI": price()})
    assert result["positions"][0]["unrealized_gain"] is None
    assert any("Missing cost basis" in item for item in result["limitations"])
    with pytest.raises(ValueError, match="Missing cost basis"):
        calculations.tax_estimate(records, calculations.TaxArgs(
            lot_id="l1", quantity=1, price=100, sale_date=date(2026, 1, 2),
            short_term_rate=".3", long_term_rate=".15", jurisdiction="US",
        ))


def test_tax_holding_period_and_account_rules():
    records = FinancialRecords.model_validate(snapshot())
    args = calculations.TaxArgs(
        lot_id="l1", quantity=1, price=100, sale_date=date(2026, 1, 1),
        short_term_rate=".3", long_term_rate=".15", jurisdiction="US",
    )
    assert calculations.tax_estimate(records, args)["estimated_tax"] == "6.0"
    args = args.model_copy(update={"sale_date": date(2026, 1, 2)})
    assert calculations.tax_estimate(records, args)["estimated_tax"] == "3.00"
    records.accounts[0].type = "retirement"
    assert calculations.tax_estimate(records, args)["estimated_tax"] is None
    with pytest.raises(ValueError, match="quantity"):
        calculations.tax_estimate(records, args.model_copy(update={"quantity": Decimal(3)}))


def test_zero_return_retirement_and_inflation():
    result = calculations.retirement(calculations.RetirementArgs(
        initial=1000, monthly_savings=100, years=10, annual_return=0,
        inflation=".02", target=25000, annual_withdrawal=1000,
    ))
    assert result["nominal_value"] == "13000.00"
    assert result["required_monthly_savings"] == "200.00"
    assert Decimal(result["real_value"]) < Decimal(result["nominal_value"])
    assert len(result["withdrawal_projection"]) == 30
    assert result["withdrawal_projection"][-1]["balance"] == "0.00"


def test_large_projection_and_invalid_numeric_boundaries():
    result = calculations.retirement(calculations.RetirementArgs(
        initial="1000000000000000", monthly_savings="1000", years=80,
        annual_return=1, inflation=0,
    ))
    assert Decimal(result["nominal_value"]).is_finite()
    data = snapshot()
    data["lots"][0]["quantity"] = "1e100"
    with pytest.raises(ValidationError):
        FinancialRecords.model_validate(data)
    with pytest.raises(ValueError, match="numerical limits"):
        calculations.performance(calculations.PerformanceArgs(prices=[.00000001, 1e18]))


def test_us_leap_day_holding_period():
    records = FinancialRecords.model_validate(snapshot())
    records.lots[0].acquisition_date = date(2024, 2, 29)
    result = calculations.tax_estimate(records, calculations.TaxArgs(
        lot_id="l1", quantity=1, price=100, sale_date=date(2025, 3, 1),
        short_term_rate=".3", long_term_rate=".15", jurisdiction="US",
    ))
    assert result["long_term"]


def test_performance_and_cashflow_returns_are_distinct():
    output = calculations.performance(calculations.PerformanceArgs(prices=[100, 120, 90, 110]))
    assert output["price_return"] == pytest.approx(.1)
    assert output["maximum_drawdown"] == pytest.approx(-.25)
    flows = calculations.XirrArgs(cash_flows=[
        {"date": "2025-01-01", "amount": "-1000"},
        {"date": "2026-01-01", "amount": "1100"},
    ])
    assert calculations.xirr(flows)["xirr"] == pytest.approx(.1)
    with pytest.raises(ValidationError):
        calculations.PerformanceArgs(prices=[100, float("nan")])
    with pytest.raises(ValueError, match="positive and negative"):
        calculations.xirr(calculations.XirrArgs(cash_flows=[
            {"date": "2025-01-01", "amount": "1000"}, {"date": "2026-01-01", "amount": "1100"},
        ]))


def test_dcf_sensitivity_and_rebalance_conservation():
    result = calculations.valuation(calculations.ValuationArgs(
        annual_cash_flow=100, growth_rates=[".05"] * 5,
        discount_rate=".1", terminal_growth=".02", shares=10, net_debt=50,
    ))
    values = [Decimal(row["value_per_share"]) for row in result["scenarios"]]
    assert values[0] > values[1] > values[2]
    changes = calculations.allocation(calculations.AllocationArgs(
        values={"VTI": 300, "CASH": 100}, targets={"VTI": ".5", "CASH": ".5"},
    ))
    assert changes["changes"] == {"VTI": "-100.0", "CASH": "100.0"}
    assert sum(Decimal(value) for value in changes["changes"].values()) == 0
    with pytest.raises(ValidationError):
        calculations.AllocationArgs(values={"VTI": 100}, targets={"VTI": ".9"})


@pytest.mark.parametrize("change", [
    lambda data: data["lots"][0].update(account_id="unknown"),
    lambda data: data["lots"].append(deepcopy(data["lots"][0])),
    lambda data: data["lots"][0].update(quantity="NaN"),
    lambda data: data["lots"][0].update(acquisition_date="2027-01-01"),
    lambda data: data.update(as_of="2099-01-01"),
    lambda data: data["transactions"][0].update(symbol=None),
])
def test_invalid_records_rejected(change):
    data = snapshot()
    change(data)
    with pytest.raises(ValidationError):
        FinancialRecords.model_validate(data)


def test_missing_prices_and_mixed_currencies_fail():
    records = FinancialRecords.model_validate(snapshot())
    with pytest.raises(ValueError, match="Missing price"):
        calculations.portfolio(records, {})
    records.assets[0].currency = "EUR"
    with pytest.raises(ValueError, match="multiple currencies"):
        calculations.portfolio(records, {"VTI": price()})


def test_revision_conflict_and_atomic_csv_import(store):
    with pytest.raises(ValueError, match="changed"):
        store.save_records(RecordsUpdate(
            records=FinancialRecords.model_validate(snapshot()), revision=0, confirmed=True,
        ))
    invalid = CSVImport(
        csv="id,account_id,symbol,acquisition_date,quantity,cost_per_share\n"
            "new,unknown,VTI,2025-01-01,5,100\n",
        revision=1, as_of=date(2026, 1, 1), confirmed=True,
    )
    with pytest.raises(ValidationError):
        store.import_lots(invalid)
    assert len(store.records().lots) == 2
    result = store.import_lots(invalid.model_copy(update={
        "csv": invalid.csv.replace("unknown", "a1").replace(",100\n", ",\n"),
    }))
    assert result["revision"] == 2
    assert len(store.records().lots) == 1
    assert store.records().lots[0].cost_per_share is None
    assert store.records().transactions[0].id == "t1"


def test_records_and_journal_encrypted_and_reopenable(store):
    store.append("recommendation", {"private_balance": "987654321"}, record_id="r1")
    store.save_outcome(DecisionOutcome(
        recommendation_id="r1", observed_at=date(2026, 1, 1), outcome="Reviewed only",
    ))
    raw = store.history.path.read_bytes()
    assert b"Private brokerage" not in raw
    assert b"987654321" not in raw
    reopened = FinanceStore(History(store.history.path))
    assert reopened.records().accounts[0].name == "Private brokerage"
    assert reopened.journal("recommendation")[0]["data"]["private_balance"] == "987654321"
    with pytest.raises(ValueError, match="Unknown recommendation"):
        store.save_outcome(DecisionOutcome(
            recommendation_id="missing", observed_at=date(2026, 1, 1), outcome="No",
        ))


def test_financial_access_requires_consent_and_progressive_loading(store):
    settings = Settings(_env_file=None)
    financial = FinancialTools(store, settings)
    skills = SkillManager()
    executor = ToolExecutor(settings, financial, skills)
    assert skills.tool_names([], True, financial.tools) == []
    assert "get_financial_profile" not in skills.tool_names(
        ["financial-profile"], False, financial.tools,
    )
    with pytest.raises(ValueError, match="consent"):
        executor.execute_financial("get_financial_profile", {}, False)
    assert "get_financial_profile" in skills.tool_names(["financial-profile"], True, financial.tools)


def test_read_executor_parallel_dependencies_and_invalid_dags():
    barrier = Barrier(2)
    def read():
        barrier.wait(timeout=2)
        return {"read": True}
    operations = [
        ReadOperation("a", read), ReadOperation("b", read),
        ReadOperation("c", lambda: {"after": True}, ("a", "b")),
    ]
    assert ReadExecutor().execute(operations)["c"] == {"after": True}
    for invalid in (
        [ReadOperation("a", read, ("missing",))],
        [ReadOperation("a", read, ("b",)), ReadOperation("b", read, ("a",))],
        [ReadOperation("a", read), ReadOperation("a", read)],
    ):
        with pytest.raises(ValueError):
            ReadExecutor().execute(invalid)


def test_transient_retry_is_bounded_but_invalid_input_is_not_retried():
    attempts = []
    def operation():
        attempts.append(1)
        response = httpx.Response(503, request=httpx.Request("GET", "https://example.com"))
        response.raise_for_status()
    with pytest.raises(httpx.HTTPStatusError):
        execute_read(operation)
    assert len(attempts) == 2
    attempts.clear()
    def invalid():
        attempts.append(1)
        raise ValueError("Invalid")
    with pytest.raises(ValueError):
        execute_read(invalid)
    assert len(attempts) == 1


def action(name, args):
    return {"tool_calls": [{"id": "call", "type": "function",
                           "function": {"name": name, "arguments": json.dumps(args)}}]}


def fake_model(monkeypatch, responses, captured, contexts=None):
    responses = iter(responses)
    class Model:
        def __init__(self, *args):
            pass
        def validate_model(self, *args, **kwargs):
            pass
        def complete(self, model, messages, tools, **kwargs):
            captured.append(deepcopy(tools))
            if contexts is not None:
                contexts.append(deepcopy(messages))
            return next(responses)
    monkeypatch.setattr(planner, "Provider", Model)


def skill_report(source):
    return {
        "summary": "Projection with explicit assumptions.", "suggestions": [],
        "limitations": ["Constant returns, not a forecast."],
        "facts": [{"text": "Nominal projected balance 2200.", "source_ids": [source]}],
        "analysis": ["Savings increase the projected balance."],
        "assumptions": ["No taxes or fees; zero return scenario."],
        "recommendation": "Compare scenarios before deciding.",
        "alternatives": ["Save more or extend the horizon."], "risks": ["Inflation"],
        "confidence": "moderate", "data_as_of": "2026-01-01",
    }


def test_agent_retirement_skill_finishes_without_unrelated_market_fetch(monkeypatch, store):
    captured = []
    fake_model(monkeypatch, [
        action("load_skill", {"skill": "retirement-planning"}),
        action("calculate_retirement", {
            "initial": "1000", "monthly_savings": "100", "years": 1,
            "annual_return": "0", "inflation": "0",
        }),
        action("submit_report", skill_report("s2_1")),
    ], captured)
    config = Settings(_env_file=None, max_agent_steps=4, history_db_path=store.history.path)
    result = agent.AgentOrchestrator(config, store).run(
        ResearchRequest(model="test", question="Project a hypothetical year with zero return.")
    )
    assert "calculate_retirement" not in [tool["function"]["name"] for tool in captured[0]]
    assert "calculate_retirement" in [tool["function"]["name"] for tool in captured[1]]
    assert result["skills"] == {"retirement-planning": "1"}
    assert result["evidence"]["s2_1"]["data"]["nominal_value"] == "2200.00"
    assert store.journal("recommendation")[0]["data"]["run_id"] == result["run_id"]


def test_agent_read_plan_uses_loaded_tools_and_financial_evidence(monkeypatch, store):
    args = {"initial": "1000", "monthly_savings": "100", "years": 1,
            "annual_return": "0", "inflation": "0"}
    fake_model(monkeypatch, [
        action("load_skill", {"skill": "retirement-planning"}),
        action("execute_read_plan", {"steps": [
            {"id": "baseline", "tool": "calculate_retirement", "arguments": args},
            {"id": "alternative", "tool": "calculate_retirement",
             "arguments": {**args, "monthly_savings": "200"}, "depends_on": ["baseline"]},
        ]}),
        action("submit_report", skill_report("s2_1")),
    ], [])
    result = agent.AgentOrchestrator(
        Settings(_env_file=None, max_agent_steps=4, history_db_path=store.history.path), store,
    ).run(ResearchRequest(model="test", question="Compare hypothetical savings scenarios."))
    results = result["evidence"]["s2_1"]["data"]["results"]
    assert results["baseline"]["nominal_value"] == "2200.00"
    assert results["alternative"]["nominal_value"] == "3400.00"


def test_agent_cannot_fetch_unconsented_financial_records(monkeypatch, store):
    fake_model(monkeypatch, [
        action("load_skill", {"skill": "financial-profile"}),
        action("get_financial_profile", {}),
        action("ask_user", {"question": "Authorize manual records?",
                            "missing_fields": ["financial_data_consent"]}),
    ], [])
    result = agent.AgentOrchestrator(
        Settings(_env_file=None, max_agent_steps=4, history_db_path=store.history.path), store,
    ).run(ResearchRequest(model="test", question="Review my finances."))
    assert not result["evidence"]
    assert result["tool_errors"]
    assert "Private brokerage" not in json.dumps(result)


def test_agent_reads_approved_holdings_and_goals_instead_of_premature_clarification(monkeypatch, store):
    captured, contexts, checkpoints = [], [], []
    report = skill_report("s4_1")
    report["summary"] = "Review the saved manual portfolio and retirement goal."
    report["facts"] = [
        {"text": "Manual portfolio value is 400 USD including cash.", "source_ids": ["s4_1"]},
        {"text": "The saved goal is retirement.", "source_ids": ["s2_1"]},
    ]
    fake_model(monkeypatch, [
        action("ask_user", {
            "question": "Could you share your holdings, allocations and financial goals?",
            "missing_fields": ["holdings", "asset_allocations", "financial_goals"],
        }),
        action("get_financial_context", {}),
        action("load_skill", {"skill": "portfolio-analysis"}),
        action("calculate_portfolio", {}),
        action("submit_report", report),
    ], captured, contexts)
    financial = FinancialTools(store, Settings(_env_file=None))
    monkeypatch.setattr(financial.market, "quote", lambda symbol: price(symbol))
    monkeypatch.setattr(agent, "FinancialTools", lambda *args: financial)
    result = agent.AgentOrchestrator(
        Settings(_env_file=None, max_agent_steps=6, history_db_path=store.history.path), store,
    ).run(
        ResearchRequest(model="test", question="Can you get them by calling the tools?",
                        include_financial_data=True),
        checkpoint=lambda state: checkpoints.append(state.model_copy(deep=True)),
    )
    assert "clarification" not in result
    assert result["tool_errors"][0]["tool"] == "ask_user"
    assert "get_financial_context" in result["tool_errors"][0]["error"]
    assert "get_financial_context" in {tool["function"]["name"] for tool in captured[0]}
    feedback = [json.loads(message["content"]) for message in contexts[1] if message["role"] == "tool"]
    assert "get_financial_context" in feedback[-1]["error"]
    retrieved = [json.loads(message["content"]) for message in contexts[2] if message["role"] == "tool"]
    assert retrieved[-1]["data"]["goals"][0]["name"] == "Retirement"
    assert len(retrieved[-1]["data"]["lots"]) == 2
    assert "transactions" not in retrieved[-1]["data"]
    assert result["evidence"]["s4_1"]["data"]["portfolio_value"] == "400"
    assert checkpoints[-1].financial_context_attempted


def test_agent_broker_tool_reuses_prefetched_holdings_and_returns_them_to_model(monkeypatch, store):
    reads, captured, contexts = [], [], []
    holdings = {"holdings": [{"symbol": "VTI", "quantity": "3"}]}

    class Broker:
        def __init__(self, settings):
            pass

        def holdings(self):
            reads.append(1)
            return holdings

    monkeypatch.setattr(tool_executor, "Broker", Broker)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: price(symbol))
    fake_model(monkeypatch, [
        action("get_broker_holdings", {}),
        action("yahoo_quote", {"symbol": "VTI"}),
        action("submit_report", skill_report("portfolio")),
    ], captured, contexts)
    result = agent.AgentOrchestrator(
        Settings(_env_file=None, max_agent_steps=4, history_db_path=store.history.path), store,
    ).run(ResearchRequest(model="test", question="Get my linked broker holdings.",
                          include_portfolio=True))
    assert reads == [1]
    assert result["evidence"]["portfolio"]["data"] == holdings
    assert not result["tool_errors"]
    first_tools = {tool["function"]["name"] for tool in captured[0]}
    assert "get_broker_holdings" in first_tools
    assert "get_financial_context" not in first_tools
    observations = [json.loads(message["content"]) for message in contexts[1]
                    if message["role"] == "tool"]
    assert observations[-1] == {"source_id": "portfolio", "data": holdings}


def test_unknown_fact_citation_is_rejected_then_clarified(monkeypatch, store):
    fake_model(monkeypatch, [
        action("load_skill", {"skill": "retirement-planning"}),
        action("calculate_retirement", {"initial": "1000", "monthly_savings": "100",
                                       "years": 1, "annual_return": "0", "inflation": "0"}),
        action("submit_report", skill_report("unknown")),
        action("ask_user", {"question": "Confirm assumptions?", "missing_fields": ["assumptions"]}),
    ], [])
    result = agent.AgentOrchestrator(
        Settings(_env_file=None, max_agent_steps=5, history_db_path=store.history.path), store,
    ).run(ResearchRequest(model="test", question="A hypothetical planning question."))
    assert result["clarification"]
    assert result["tool_errors"][0]["tool"] == "submit_report"
    assert "unknown or failed" in result["tool_errors"][0]["error"]


def test_personalized_advice_requires_reviewed_profile_goals_and_portfolio(monkeypatch, store):
    report = skill_report("s2_1")
    report["suggestions"] = [{
        "symbol": "VTI", "action": "consider_buy", "rationale": "Review an additional investment.",
        "risks": ["Market risk"], "source_ids": ["s2_1"],
    }]
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: price(symbol))
    fake_model(monkeypatch, [
        action("load_skill", {"skill": "buy-sell-advisor"}),
        action("yahoo_quote", {"symbol": "VTI"}),
        action("submit_report", report),
        action("get_financial_context", {}),
        action("ask_user", {"question": "Which allocation targets do you prefer?",
                            "missing_fields": ["allocation_targets"]}),
    ], [])
    result = agent.AgentOrchestrator(
        Settings(_env_file=None, max_agent_steps=6, history_db_path=store.history.path), store,
    ).run(ResearchRequest(model="test", question="Should I buy VTI?", include_financial_data=True))
    assert "Retrieve profile/goals" in result["tool_errors"][0]["error"]
    assert not result["report"]["suggestions"]


@pytest.mark.parametrize("use_context", [False, True])
def test_personalized_advice_accepts_deterministic_review_and_journals_evidence(
    monkeypatch, store, use_context,
):
    report = skill_report("s2_1")
    report["suggestions"] = [{
        "symbol": "VTI", "action": "consider_buy", "rationale": "Qualified decision support.",
        "risks": ["Market risk"], "source_ids": ["s2_1"],
    }]
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: price(symbol))
    personal_reads = (
        [{"id": "context", "tool": "get_financial_context", "arguments": {}}] if use_context else
        [{"id": "profile", "tool": "get_financial_profile", "arguments": {}},
         {"id": "goals", "tool": "get_financial_goals", "arguments": {}}]
    )
    fake_model(monkeypatch, [
        action("load_skill", {"skill": "buy-sell-advisor"}),
        action("execute_read_plan", {"steps": [
            *personal_reads,
            {"id": "portfolio", "tool": "calculate_portfolio", "arguments": {}},
        ]}),
        action("submit_report", report),
    ], [])
    result = agent.AgentOrchestrator(
        Settings(_env_file=None, max_agent_steps=4, history_db_path=store.history.path), store,
    ).run(ResearchRequest(model="test", question="Should I buy VTI?", include_financial_data=True))
    assert result["report"]["suggestions"][0]["action"] == "consider_buy"
    assert result["evidence"]["s2_1"]["data"]["results"]["portfolio"]["portfolio_value"] == "400"


def test_agent_clarification_is_saved_as_a_turn_and_next_turn_keeps_history(monkeypatch, tmp_path):
    fake_model(monkeypatch, [
        action("ask_user", {"question": "What is your cost basis?", "missing_fields": ["cost_basis"]}),
    ], [])
    settings = Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        body = {"model": "test", "question": "Should I sell VTI?"}
        cid = client.post("/api/conversations", headers=headers, json=body).json()["id"]
        result = client.post("/api/chat", headers=headers,
                             json={**body, "conversation_id": cid})
        assert result.status_code == 200, result.text
        assert result.json()["result"]["clarification"]["missing_fields"] == ["cost_basis"]
        turn = client.get(f"/api/conversations/{cid}", headers=headers).json()["turns"][0]
        assert turn["status"] == "completed"
        assert turn["execution"]["status"] == "completed"


def test_finance_endpoints_authorized_confirmed_and_persistent(tmp_path):
    settings = Settings(_env_file=None, history_db_path=tmp_path / "history.sqlite3")
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        assert client.get("/api/finance/records").status_code == 403
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        assert client.get("/api/finance/records", headers=headers).json()["revision"] == 0
        body = {"records": snapshot(), "revision": 0, "confirmed": False}
        assert client.put("/api/finance/records", headers=headers, json=body).status_code == 422
        body["confirmed"] = True
        assert client.put("/api/finance/records", headers=headers, json=body).status_code == 200
        assert client.put("/api/finance/records", headers=headers, json=body).status_code == 400
        assert client.get("/api/finance/schema", headers=headers).status_code == 200
        assert client.get("/api/finance/monitor", headers=headers).json()["enabled"] is False
        assert client.put("/api/finance/monitor", headers=headers, json={
            "enabled": True, "interval_minutes": 1,
        }).status_code == 422
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        assert client.get("/api/finance/records", headers=headers).json()["revision"] == 1


def test_invalid_watchlist_is_not_accepted():
    with pytest.raises(ValidationError):
        MonitorSettings(watchlist=[{"symbol": "VTI", "above": "90", "below": "100"}])
    with pytest.raises(ValidationError):
        MonitorSettings(watchlist=[{"symbol": "VTI"}, {"symbol": "vti"}])


def test_finance_reader_does_not_recover_active_chat(store):
    request = ResearchRequest(model="test", question="Research VTI")
    conversation = store.history.create(request)
    turn = store.history.append(conversation["id"], request)
    reader = FinanceStore(History(store.history.path, recover_pending=False))
    assert reader.records().lots[0].id == "l1"
    with sqlite3.connect(store.history.path) as db:
        assert db.execute("SELECT status FROM turns WHERE id=?", (turn,)).fetchone()[0] == "pending"
