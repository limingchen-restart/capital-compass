import json

import httpx
import pytest

from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import ResearchRequest
from capital_compass.runtime import agent_orchestrator as agent
from capital_compass.runtime import planner, tool_executor
from capital_compass.runtime.context_manager import estimate_tokens
from capital_compass.runtime.execution_state import ExecutionConfig, ExecutionState


def call(name, args, call_id="call1"):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


def report(sources=None):
    return {
        "summary": "Research complete.",
        "suggestions": []
        if sources is None
        else [
            {
                "symbol": "VTI",
                "action": "research",
                "rationale": "Review diversification.",
                "risks": ["Market risk"],
                "source_ids": sources,
            }
        ],
        "limitations": ["Tax situation unknown."],
    }


def fake_provider(monkeypatch, responses):
    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            self.messages = messages
            return next(responses)

    monkeypatch.setattr(planner, "Provider", FakeProvider)


def request(**kwargs):
    return ResearchRequest(model="test", question="Research VTI", **kwargs)


def test_compacted_evidence_stays_complete_in_result_and_adds_limitation(monkeypatch):
    captured = []
    responses = iter([
        call("web_search", {"symbol": "VTI", "topic": "news"}),
        call("submit_report", report(["s1_1"])),
    ])

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            captured.append(messages)
            return next(responses)

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    data = {"results": [{"url": "https://example.com", "content": "x" * 30000}]}
    monkeypatch.setattr(tool_executor.tools, "search", lambda *args: data)
    result = agent.AgentOrchestrator(Settings(_env_file=None)).run(
        request(consent_search=True, compact_context=True)
    )
    assert result["evidence"]["s1_1"]["data"] == data
    response = next(item for item in captured[1] if item["role"] == "tool")
    assert len(response["content"]) < 4000
    assert json.loads(response["content"])["source_id"] == "s1_1"
    assert any("Some evidence was shortened" in item for item in result["report"]["limitations"])
    usage = result["context_usage"]
    assert usage["shortened_messages"] == 1
    assert usage["estimated_input_tokens"] <= usage["input_budget_tokens"]
    assert usage["compact_requested"]


@pytest.mark.parametrize("detail", ["context length exceeded", "invalid model template"])
def test_context_size_retries_once_but_other_400s_are_not_retried(monkeypatch, detail):
    seen = []
    responses = iter([
        call("yahoo_quote", {"symbol": "VTI"}),
        call("submit_report", report(["s1_1"])),
    ])

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            seen.append(messages)
            if len(seen) == 1:
                response = httpx.Response(
                    400, json={"error": detail},
                    request=httpx.Request("POST", "http://localhost:11434/api/chat"),
                )
                response.raise_for_status()
            return next(responses)

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    old_report = report()
    old_report["summary"] = "Long historical report. " * 300
    history = [{
        "id": 1, "created_at": "2026-11-08", "request": {"question": "Compare VTI"},
        "result": {"report": old_report, "evidence": {}},
    }]
    if "context" in detail:
        result = agent.AgentOrchestrator(Settings(_env_file=None)).run(request(), history=history)
        assert len(seen) == 3
        assert len(json.dumps(seen[1])) < len(json.dumps(seen[0]))
        assert result["report"]["suggestions"][0]["source_ids"] == ["s1_1"]
    else:
        with pytest.raises(httpx.HTTPStatusError):
            agent.AgentOrchestrator(Settings(_env_file=None)).run(request(), history=history)
        assert len(seen) == 1


def test_context_retry_is_bounded_even_if_provider_keeps_rejecting(monkeypatch):
    calls = []

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            calls.append(messages)
            httpx.Response(
                400, json={"error": "context length exceeded"},
                request=httpx.Request("POST", "http://localhost:11434/api/chat"),
            ).raise_for_status()

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    old_report = report()
    old_report["summary"] = "s" * 8000
    history = [{
        "id": 1, "created_at": "2026-11-08", "request": {"question": "Compare VTI"},
        "result": {"report": old_report, "evidence": {}},
    }]
    with pytest.raises(httpx.HTTPStatusError):
        agent.AgentOrchestrator(Settings(_env_file=None)).run(request(), history=history)
    assert len(calls) == 2


@pytest.mark.parametrize("consent", [False, True])
def test_remote_disabled_before_any_provider_call(monkeypatch, consent):
    monkeypatch.setattr(planner, "Provider", lambda *args: pytest.fail("Consent bypassed"))
    with pytest.raises(ValueError, match="temporarily disabled"):
        agent.AgentOrchestrator(Settings()).run(
            request(provider="remote", include_portfolio=True, consent_remote=consent)
        )


def test_quote_and_validated_report(monkeypatch):
    fake_provider(
        monkeypatch,
        iter(
            [
                call("yahoo_quote", {"symbol": "VTI"}),
                call("submit_report", report(["s1_1"])),
            ]
        ),
    )
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"symbol": symbol, "close": 100})
    result = agent.AgentOrchestrator(Settings()).run(request())
    assert result["report"]["suggestions"][0]["action"] == "research"
    assert result["evidence"]["s1_1"]["data"]["close"] == 100
    assert result["run_id"]


def test_new_runs_use_json_from_first_request_and_initial_plan(monkeypatch):
    seen, saved = [], []
    responses = iter([
        {"tool_calls": [{"name": "yahoo_quote", "arguments": {"symbol": "VTI"}}]},
        {"tool_calls": [{"name": "submit_report", "arguments": report(["s1_1"])}]},
    ])

    def post(self, url, payload, *args, **kwargs):
        if url.endswith("/api/show"):
            return {"capabilities": ["completion"]}
        assert url.endswith("/api/chat")
        seen.append(payload)
        return {"message": {"content": json.dumps(next(responses))}}

    monkeypatch.setattr(planner.Provider, "_post", post)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    result = agent.AgentOrchestrator(Settings(_env_file=None, max_agent_steps=2)).run(
        request(), checkpoint=lambda state: saved.append(state.model_copy(deep=True))
    )
    assert len(seen) == 2
    assert result["tool_protocol"] == "json"
    assert saved[0].structured_tools
    assert saved[0].plans[0].tool_protocol == "json"
    assert saved[-1].records[0].input["tool_protocol"] == "json"
    assert not saved[-1].errors
    assert all("format" in payload and "tools" not in payload for payload in seen)
    assert saved[-1].records[2].input["available_tools"] == ["submit_report"]
    assert result["context_usage"]["estimated_input_tokens"] == estimate_tokens(
        seen[-1]["messages"], []
    )


def test_resumed_native_prose_switches_once_to_json_actions_and_preserves_evidence(monkeypatch):
    seen = []
    events = []
    responses = iter([
        call("yahoo_quote", {"symbol": "VTI"}),
        call("submit_report", report(["s2_1"])),
    ])

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            seen.append((structured_tools, messages, tools))
            if not structured_tools:
                return {"content": "private prose instead of a tool call"}
            return next(responses)

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"symbol": symbol, "close": 100})
    config = Settings(_env_file=None, max_agent_steps=3)
    legacy = ExecutionState(
        request=request(),
        config=ExecutionConfig(**{
            field: getattr(config, field) for field in ExecutionConfig.model_fields
        }),
    )
    result = agent.AgentOrchestrator(config).run(
        request(), resume=legacy,
        progress=lambda stage, message: events.append((stage, message)),
    )
    assert [mode for mode, _, _ in seen] == [False, True, True]
    assert result["tool_protocol"] == "json"
    assert result["report"]["suggestions"][0]["source_ids"] == ["s2_1"]
    assert result["evidence"]["s2_1"]["data"]["close"] == 100
    assert [tool["function"]["name"] for tool in seen[-1][2]] == ["submit_report"]
    assert "private prose" not in json.dumps(seen[1][1])
    assert "private" not in json.dumps(events)
    assert any("switching to schema-constrained" in message for _, message in events)
    usage = result["context_usage"]
    assert usage["estimated_input_tokens"] == estimate_tokens(
        planner.tool_action_messages(seen[-1][1], seen[-1][2]), []
    )
    assert usage["estimated_input_tokens"] <= usage["input_budget_tokens"]


@pytest.mark.parametrize("repair_succeeds", [False, True])
def test_invalid_json_protocol_gets_one_repair_not_eight_prose_retries(
    monkeypatch, repair_succeeds
):
    modes = []
    responses = iter([
        call("yahoo_quote", {"symbol": "VTI"}),
        call("submit_report", report(["s2_1"])),
    ])

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            modes.append(structured_tools)
            if not structured_tools:
                return {"content": "No native tool calls"}
            if len(modes) == 1 or not repair_succeeds:
                raise planner.ToolProtocolError("Return a valid JSON tool_calls array.")
            return next(responses)

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    if repair_succeeds:
        result = agent.AgentOrchestrator(Settings(_env_file=None)).run(request())
        assert result["report"]["suggestions"][0]["source_ids"] == ["s2_1"]
        assert modes == [True, True, True]
    else:
        with pytest.raises(ValueError, match="could not produce tool actions"):
            agent.AgentOrchestrator(Settings(_env_file=None)).run(request())
        assert modes == [True, True]


@pytest.mark.parametrize("invalid_field", ["citation", "fact_citation", "action"])
def test_json_actions_still_validate_and_repair_reports(monkeypatch, invalid_field):
    invalid_report = report(["s1_1"])
    if invalid_field == "citation":
        invalid_report["suggestions"][0]["source_ids"] = ["unknown"]
    elif invalid_field == "fact_citation":
        invalid_report["facts"] = [{"text": "Unsupported portfolio claim.",
                                    "source_ids": ["invented_portfolio"]}]
    else:
        invalid_report["suggestions"][0]["action"] = "buy"
    feedback_seen = []
    responses = iter([
        call("yahoo_quote", {"symbol": "VTI"}),
        call("submit_report", invalid_report),
        call("submit_report", report(["s1_1"])),
    ])

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            if messages[-1]["role"] == "tool":
                feedback_seen.append(json.loads(messages[-1]["content"]))
            return next(responses)

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    result = agent.AgentOrchestrator(Settings(_env_file=None, max_agent_steps=4)).run(request())
    assert result["report"]["suggestions"][0]["source_ids"] == ["s1_1"]
    assert result["tool_errors"][0]["error_type"] == (
        "ValidationError" if invalid_field == "action" else "ValueError"
    )
    feedback = feedback_seen[-1]
    assert feedback["valid_source_ids"] == ["s1_1"]
    assert "only for claims actually supported" in feedback["repair_instruction"]
    assert "relabel unsupported portfolio claims" in feedback["repair_instruction"]
    assert len(result["evidence"]) == 1


def test_report_rejected_before_research_instructs_model_to_retrieve_evidence(monkeypatch):
    responses = iter([
        call("submit_report", report(["invented_portfolio"])),
        call("yahoo_quote", {"symbol": "VTI"}),
        call("submit_report", report(["s2_1"])),
    ])
    feedback_seen = []

    class Provider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            if messages[-1]["role"] == "tool":
                feedback_seen.append(json.loads(messages[-1]["content"]))
            return next(responses)

    monkeypatch.setattr(planner, "Provider", Provider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    result = agent.AgentOrchestrator(Settings(_env_file=None, max_agent_steps=4)).run(request())
    feedback = feedback_seen[0]
    assert feedback["valid_source_ids"] == []
    assert "retrieve evidence before submitting another report" in feedback["repair_instruction"]
    assert result["report"]["suggestions"][0]["source_ids"] == ["s2_1"]


def test_json_mode_does_not_authorize_search_without_consent(monkeypatch):
    responses = iter([
        call("web_search", {"symbol": "VTI", "topic": "news"}),
        call("yahoo_quote", {"symbol": "VTI"}),
        call("submit_report", report(["s2_1"])),
    ])

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            return next(responses)

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    monkeypatch.setattr(tool_executor.tools, "search", lambda *args: pytest.fail("Unauthorized search"))
    result = agent.AgentOrchestrator(Settings(_env_file=None, max_agent_steps=4)).run(request())
    assert result["tool_errors"][0]["tool"] == "web_search"
    assert set(result["evidence"]) == {"s2_1"}


def test_json_context_retry_preserves_protocol_and_still_repairs_invalid_envelope(monkeypatch):
    modes = []
    responses = iter([
        call("yahoo_quote", {"symbol": "VTI"}),
        call("submit_report", report(["s2_1"])),
    ])

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            modes.append(structured_tools)
            if not structured_tools:
                return {"content": "No native tool calls"}
            if len(modes) == 1:
                httpx.Response(
                    400, json={"error": "context length exceeded"},
                    request=httpx.Request("POST", "http://localhost:11434/api/chat"),
                ).raise_for_status()
            if len(modes) == 2:
                raise planner.ToolProtocolError("Return a valid JSON tool_calls array.")
            return next(responses)

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    old_report = report()
    old_report["summary"] = "Historical report. " * 400
    history = [{
        "id": 1, "created_at": "2026-11-08", "request": {"question": "Compare VTI"},
        "result": {"report": old_report, "evidence": {}},
    }]
    result = agent.AgentOrchestrator(Settings(_env_file=None)).run(request(), history=history)
    assert modes == [True, True, True, True]
    assert result["report"]["suggestions"][0]["source_ids"] == ["s2_1"]


def test_final_step_only_advertises_report_and_rejects_more_research(monkeypatch):
    seen = []

    class FakeProvider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            seen.append(tools)
            return call("yahoo_quote", {"symbol": "VTI"})

    monkeypatch.setattr(planner, "Provider", FakeProvider)
    quotes = []
    monkeypatch.setattr(
        tool_executor.tools, "quote", lambda symbol: quotes.append(symbol) or {"close": 100}
    )
    with pytest.raises(ValueError, match="Tool calls: 2; report attempts: 0"):
        agent.AgentOrchestrator(Settings(_env_file=None, max_agent_steps=2)).run(request())
    assert [tool["function"]["name"] for tool in seen[-1]] == ["submit_report"]
    assert quotes == ["VTI"]


def test_progress_tracks_real_stages_without_model_reasoning_or_private_inputs(monkeypatch):
    first = call("yahoo_quote", {"symbol": "VTI"})
    first["reasoning_content"] = "private model reasoning"
    fake_provider(monkeypatch, iter([first, call("submit_report", report(["s1_1"]))]))
    monkeypatch.setattr(
        tool_executor.tools, "quote", lambda symbol: {"symbol": symbol, "private-data": "not for activity"}
    )
    events = []
    agent.AgentOrchestrator(Settings()).run(
        ResearchRequest(model="test", question="private question"),
        progress=lambda stage, message: events.append((stage, message)),
    )
    stages = [stage for stage, message in events]
    assert stages == [
        "preparing",
        "model",
        "model_complete",
        "tool",
        "tool_complete",
        "model",
        "model_complete",
        "report",
    ]
    assert "step 1 of" in events[1][1]
    assert "Yahoo" in events[3][1]
    assert "private" not in json.dumps(events)
    assert "not for activity" not in json.dumps(events)


def test_unknown_source_is_not_accepted(monkeypatch):
    fake_provider(
        monkeypatch,
        iter(
            [
                call("yahoo_quote", {"symbol": "VTI"}),
                call("submit_report", report(["fake"])),
                call("submit_report", report(["fake"])),
            ]
        ),
    )
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    with pytest.raises(ValueError, match="step limit"):
        agent.AgentOrchestrator(Settings(max_agent_steps=3)).run(request())


def test_unauthorized_search_not_executed(monkeypatch):
    fake_provider(
        monkeypatch,
        iter(
            [
                call("web_search", {"symbol": "VTI", "topic": "news"}),
                call("yahoo_quote", {"symbol": "VTI"}),
                call("submit_report", report()),
            ]
        ),
    )
    monkeypatch.setattr(tool_executor.tools, "search", lambda *args: pytest.fail("Search unauthorized"))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    result = agent.AgentOrchestrator(Settings()).run(request())
    assert all(source["tool"] != "web_search" for source in result["evidence"].values())


def test_failed_quote_not_evidence(monkeypatch):
    fake_provider(
        monkeypatch,
        iter(
            [
                call("yahoo_quote", {"symbol": "VTI"}),
                call("submit_report", report()),
            ]
        ),
    )

    def fail(symbol):
        raise ValueError("Unavailable")

    monkeypatch.setattr(tool_executor.tools, "quote", fail)
    result = agent.AgentOrchestrator(Settings()).run(request())
    assert result["evidence"] == {}
    assert result["tool_errors"][0]["tool"] == "yahoo_quote"


def test_portfolio_only_fetched_with_opt_in(monkeypatch):
    monkeypatch.setattr(tool_executor, "Broker", lambda *args: pytest.fail("Portfolio accessed"))
    fake_provider(
        monkeypatch,
        iter(
            [
                call("yahoo_quote", {"symbol": "VTI"}),
                call("submit_report", report()),
            ]
        ),
    )
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    assert "portfolio" not in agent.AgentOrchestrator(Settings()).run(request())["evidence"]


def test_authorized_portfolio_included(monkeypatch):
    class FakeBroker:
        def __init__(self, settings):
            pass

        def holdings(self):
            return {"holdings": [{"symbol": "VTI", "value": 123}]}

    monkeypatch.setattr(tool_executor, "Broker", FakeBroker)
    fake_provider(
        monkeypatch,
        iter(
            [
                call("yahoo_quote", {"symbol": "VTI"}),
                call("submit_report", report(["portfolio"])),
            ]
        ),
    )
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    result = agent.AgentOrchestrator(Settings()).run(request(include_portfolio=True))
    assert result["evidence"]["portfolio"]["data"]["holdings"][0]["value"] == 123


def test_search_query_is_constructed_not_free_text(monkeypatch):
    fake_provider(
        monkeypatch,
        iter(
            [
                call("web_search", {"symbol": "VTI", "topic": "news"}),
                call("submit_report", report(["s1_1"])),
            ]
        ),
    )
    queries = []
    monkeypatch.setattr(tool_executor.tools, "search", lambda settings, query: queries.append(query) or {})
    agent.AgentOrchestrator(Settings()).run(request(consent_search=True))
    assert queries == ["VTI news"]


def test_no_data_report_requires_real_tool_attempt_and_recovers(monkeypatch):
    future_report = {
        "summary": "The current date is in the future; no data is available.",
        "suggestions": [],
        "limitations": ["Date is beyond training cutoff."],
    }
    fake_provider(
        monkeypatch,
        iter(
            [
                call("submit_report", future_report),
                call("yahoo_quote", {"symbol": "VTI"}),
                call("submit_report", report(["s2_1"])),
            ]
        ),
    )
    monkeypatch.setattr(
        tool_executor.tools,
        "quote",
        lambda symbol: {"symbol": symbol, "close": 100, "price_as_of": "2026-11-06T00:00:00-05:00"},
    )
    result = agent.AgentOrchestrator(Settings()).run(request())
    assert result["report"]["summary"] == "Research complete."
    assert "first call yahoo_quote" in result["tool_errors"][0]["error"]
    assert result["evidence"]["s2_1"]["data"]["price_as_of"].startswith("2026-11-06")


def test_invalid_quote_and_unauthorized_search_do_not_count_as_data_attempt(monkeypatch):
    fake_provider(
        monkeypatch,
        iter(
            [
                call("yahoo_quote", {"symbol": "invalid symbol"}),
                call("web_search", {"symbol": "VTI", "topic": "news"}),
                call("submit_report", report()),
            ]
        ),
    )
    monkeypatch.setattr(tool_executor.tools, "quote", lambda *args: pytest.fail("Invalid ticker used"))
    with pytest.raises(ValueError, match="step limit"):
        agent.AgentOrchestrator(Settings(max_agent_steps=3)).run(request())


def test_runtime_date_context_is_authoritative_and_timezone_explicit(monkeypatch):
    from datetime import UTC, datetime

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 8, 4, 0, tzinfo=UTC)

    monkeypatch.setattr(agent, "datetime", FixedClock)
    seen = []

    class Provider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            seen.append(messages[1]["content"])
            return (
                call("yahoo_quote", {"symbol": "VTI"})
                if len(seen) == 1
                else call("submit_report", report())
            )

    monkeypatch.setattr(planner, "Provider", Provider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    agent.AgentOrchestrator(Settings()).run(request())
    context = json.loads(seen[0])
    assert context["current_date"] == "2026-11-08"
    assert context["current_date_timezone"] == "UTC"
    assert context["current_datetime_utc"].startswith("2026-11-08T04:00")
    assert context["local_date"]
    assert "later than your training cutoff" in planner.SYSTEM


def test_general_comparison_without_personal_details_preserves_assumptions_and_consent(monkeypatch):
    messages_seen = []
    responses = iter(
        [
            call("yahoo_quote", {"symbol": "VTI"}),
            call(
                "submit_report",
                {
                    "summary": "General comparison using a hypothetical long-term diversification goal.",
                    "suggestions": [
                        {
                            "symbol": "VTI",
                            "action": "research",
                            "rationale": "Research broad stock exposure; this is not a personal buy instruction.",
                            "risks": ["Equity market risk"],
                            "source_ids": ["s1_1"],
                        }
                    ],
                    "limitations": [
                        "Tax status and holdings unknown; personal suitability not established."
                    ],
                },
            ),
        ]
    )

    class Provider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            messages_seen.append(messages[1]["content"])
            return next(responses)

    monkeypatch.setattr(planner, "Provider", Provider)
    monkeypatch.setattr(tool_executor, "Broker", lambda *args: pytest.fail("Portfolio not authorized"))
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"symbol": symbol, "close": 100})
    result = agent.AgentOrchestrator(Settings()).run(request(risk_tolerance="low", horizon_years=7))
    context = json.loads(messages_seen[0])
    assert context["portfolio_included"] is False
    assert context["risk_tolerance"] == "low"
    assert context["horizon_years"] == 7
    assert result["report"]["suggestions"][0]["action"] == "research"
    assert "hypothetical" in result["report"]["summary"]
    assert "personal suitability not established" in result["report"]["limitations"][0]
    assert "Personal details are optional" in planner.SYSTEM


def test_report_validation_feedback_enables_repair_without_leaking_inputs(monkeypatch, caplog):
    malformed = report(["s1_1"])
    malformed["suggestions"][0]["action"] = "compare"
    malformed["suggestions"][0]["risks"] = "PRIVATE-PORTFOLIO-VALUE"
    malformed["PRIVATE-EXTRA-FIELD"] = "PRIVATE-INPUT"
    replies = iter(
        [
            call("yahoo_quote", {"symbol": "VTI"}),
            call("submit_report", malformed),
            call("submit_report", report(["s1_1"])),
        ]
    )
    feedback_seen = []

    class Provider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, *, structured_tools=False):
            pass

        def complete(self, model, messages, tools, *, structured_tools=False):
            if messages[-1]["role"] == "tool":
                feedback_seen.append(json.loads(messages[-1]["content"]))
            return next(replies)

    monkeypatch.setattr(planner, "Provider", Provider)
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    result = agent.AgentOrchestrator(Settings()).run(request())
    feedback = feedback_seen[-1]
    fields = {issue["field"]: issue for issue in feedback["validation_issues"]}
    assert fields["suggestions.0.action"]["type"] == "literal_error"
    assert "research" in fields["suggestions.0.action"]["message"]
    assert fields["suggestions.0.risks"]["type"] == "list_type"
    assert fields["<unknown_field>"]["type"] == "extra_forbidden"
    assert feedback["valid_source_ids"] == ["s1_1"]
    assert "PRIVATE" not in json.dumps(feedback)
    assert "PRIVATE" not in caplog.text
    assert "suggestions.0.action" in caplog.text
    assert result["report"]["suggestions"][0]["action"] == "research"


def test_repeated_invalid_report_surfaces_fields_at_step_limit(monkeypatch):
    malformed = report(["s1_1"])
    malformed["limitations"] = "not an array"
    fake_provider(
        monkeypatch,
        iter(
            [
                call("yahoo_quote", {"symbol": "VTI"}),
                call("submit_report", malformed),
                call("submit_report", malformed),
            ]
        ),
    )
    monkeypatch.setattr(tool_executor.tools, "quote", lambda symbol: {"close": 100})
    with pytest.raises(ValueError, match=r"Invalid fields: limitations \(list_type\)"):
        agent.AgentOrchestrator(Settings(max_agent_steps=3)).run(request())
