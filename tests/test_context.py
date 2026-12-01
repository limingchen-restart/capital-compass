import json
from copy import deepcopy

import pytest
from pydantic import ValidationError

from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import AppSettingsUpdate, ResearchRequest
from capital_compass.runtime.context_manager import ContextManager, estimate_tokens, shorten


def saved_turn(index=1, summary="A dated report", portfolio=None):
    return {
        "id": index,
        "created_at": "2026-11-08T00:00:00+00:00",
        "request": {"question": f"Compare funds {index}"},
        "result": {
            "report": {
                "summary": summary,
                "suggestions": [
                    {
                        "symbol": "VTI",
                        "action": "research",
                        "rationale": "Diversification",
                        "risks": ["Market risk"],
                        "source_ids": ["s1_1"],
                    }
                ],
                "limitations": ["Dated"],
            },
            "evidence": {"portfolio": {"data": portfolio}} if portfolio else {},
        },
    }


def exchange(call_id, data, padding=""):
    return [
        {
            "role": "assistant",
            "content": padding,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "yahoo_quote", "arguments": '{"symbol":"VTI"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(data)},
    ]


def test_estimate_counts_unicode_tool_schemas_and_message_overhead():
    messages = [{"role": "user", "content": "\u6295\u8d44" * 100}]
    tools = [{"type": "function", "function": {"description": "x" * 3000}}]
    assert estimate_tokens(messages, tools) > estimate_tokens(messages, []) + 1000
    assert estimate_tokens(messages, []) > estimate_tokens(
        [{"role": "user", "content": "ab" * 100}], []
    )


def test_history_is_chronological_bounded_and_never_mutated():
    history = [saved_turn(index) for index in range(7)]
    original = deepcopy(history)
    context = ContextManager("Safety policy", history, 16384, 4096)
    usage = context.fit([])
    assert usage["omitted_history_turns"] == 3
    assert [pair[0]["content"] for pair in context.history_pairs] == [
        "Compare funds 3",
        "Compare funds 4",
        "Compare funds 5",
        "Compare funds 6",
    ]
    assert "historical_3_s1_1" in context.history_pairs[0][1]["content"]
    assert history == original


def test_manual_compaction_shortens_history_without_changing_citations_or_disk_data():
    history = [saved_turn(summary="s" * 5000)]
    original = deepcopy(history)
    context = ContextManager("Safety policy", history, 16384, 4096, compact=True)
    context.messages.append({"role": "user", "content": "What about risk?"})
    usage = context.fit([])
    assert usage["compact_requested"]
    assert usage["estimated_input_tokens"] < usage["estimated_input_tokens_before"]
    assert usage["shortened_messages"] == 1
    assert "historical_1_s1_1" in context.history_pairs[0][1]["content"]
    assert "truncated in model context" in context.history_pairs[0][1]["content"]
    assert context.messages[-2]["content"] == "What about risk?"
    assert history == original


def test_auto_compaction_counts_tools_and_pins_system_and_current_request():
    context = ContextManager("Do not trade.", [saved_turn()], 1600, 256)
    current = {"role": "user", "content": "Current question and risk parameters"}
    context.messages.append(current)
    context.messages.extend(exchange("q", {"source_id": "s1_1", "data": {"text": "x" * 30000}}))
    tools = [{"function": {"description": "schema" * 120}}]
    usage = context.fit(tools)
    assert usage["estimated_input_tokens_before"] > usage["input_budget_tokens"]
    assert estimate_tokens(context.messages, tools) <= 1600 - 256 - 512
    assert context.messages[0]["content"] == "Do not trade."
    assert current in context.messages
    response = next(item for item in context.messages if item["role"] == "tool")
    assert json.loads(response["content"])["source_id"] == "s1_1"
    assert response["tool_call_id"] == "q"
    assert context.reduced_evidence


def test_portfolio_compaction_marks_omissions_and_preserves_numbers():
    portfolio = {
        "holdings": [
            {"symbol": "VTI", "value": index, "name": "name" * 2000} for index in range(50)
        ],
        "retrieved_at": "2026-11-08",
    }
    original = deepcopy(portfolio)
    context = ContextManager("Safety policy", [], 3000, 256, compact=True)
    context.messages.append(
        {
            "role": "user",
            "portfolio_context": True,
            "content": json.dumps({"source_id": "portfolio", "data": portfolio}),
        }
    )
    usage = context.fit([])
    data = json.loads(context.messages[1]["content"])
    assert data["source_id"] == "portfolio"
    assert data["data"]["holdings"][0]["value"] == 0
    assert data["data"]["holdings"][-1]["context_omitted_items"] > 0
    assert usage["estimated_input_tokens"] <= usage["input_budget_tokens"]
    assert all("portfolio_context" not in message for message in context.wire_messages())
    assert "not absent holdings" in context.notice["content"]
    assert portfolio == original


def test_repeated_list_compaction_preserves_total_omission_count_and_is_stable():
    value = list(range(50))
    first = shorten(value, 2000, 20)
    second = shorten(first, 600, 8)
    third = shorten(second, 160, 3)
    assert third == [0, 1, 2, {"context_omitted_items": 47}]
    assert shorten(third, 160, 3) == third


def test_external_omission_like_data_is_not_treated_as_an_internal_count():
    assert shorten([{"context_omitted_items": "untrusted"}], 100, 3) == [
        {"context_omitted_items": "untrusted"}
    ]


def test_completed_tool_exchanges_are_dropped_atomically_and_latest_is_retained():
    context = ContextManager("Safety", [], 1300, 256)
    context.messages.append({"role": "user", "content": "Current question"})
    old = exchange("old", {"source_id": "s1_1"})
    old[0]["tool_calls"][0]["function"]["arguments"] = json.dumps({"invalid": "x" * 4000})
    context.messages.extend(old)
    context.messages.extend(exchange("latest", {"source_id": "s2_1", "data": {"close": 100}}))
    usage = context.fit([])
    assert usage["removed_tool_exchanges"] == 1
    assert [item["tool_call_id"] for item in context.messages if item["role"] == "tool"] == [
        "latest"
    ]
    calls = [call["id"] for item in context.messages for call in item.get("tool_calls", [])]
    assert calls == ["latest"]
    assert usage["estimated_input_tokens"] <= usage["input_budget_tokens"]


def test_wire_notice_is_merged_with_system_and_never_splits_tool_responses():
    context = ContextManager("Safety", [], 3000, 256, compact=True)
    context.messages.append({"role": "user", "content": "Question"})
    context.messages.extend(exchange("q", {"data": {"text": "x" * 10000}}))
    context.fit([])
    messages = context.wire_messages()
    assert [message["role"] for message in messages] == ["system", "user", "assistant", "tool"]
    assert messages[0]["content"].startswith("Safety\n\n")
    assert "Context has been compacted" in messages[0]["content"]
    assert context.messages[0]["content"] == "Safety"
    assert estimate_tokens(messages, []) <= context.input_budget


def test_non_tool_assistant_replies_are_compacted_but_current_question_is_pinned():
    context = ContextManager("Safety", [], 1500, 256)
    context.messages.extend(
        [
            {"role": "user", "content": "Question"},
            {"role": "assistant", "content": "x" * 10000},
            {"role": "user", "content": "Use tools, then call submit_report."},
        ]
    )
    usage = context.fit([])
    assert context.messages[1]["content"] == "Question"
    assert "truncated in model context" in context.messages[2]["content"]
    assert usage["estimated_input_tokens"] <= usage["input_budget_tokens"]


def test_cannot_fit_pinned_input_fails_explicitly():
    context = ContextManager("Safety", [], 1200, 256)
    current = {"role": "user", "content": "x" * 10000}
    context.messages.append(current)
    with pytest.raises(ValueError, match="Shorten the question"):
        context.fit([])
    assert current["content"] == "x" * 10000


def test_transformed_protocol_overhead_is_part_of_the_required_input_budget():
    context = ContextManager("Safety", [], 3000, 256)
    context.messages.append({"role": "user", "content": "Question"})
    assert context.fit([])["estimated_input_tokens"] < context.input_budget

    def transform(messages):
        messages[0]["content"] += "x" * 10000
        return messages

    with pytest.raises(ValueError, match="cannot fit"):
        context.fit([], message_transform=transform)
    assert context.messages[0]["content"] == "Safety"
    assert context.messages[1]["content"] == "Question"


def test_force_compaction_targets_smaller_input_even_below_normal_budget():
    context = ContextManager("Safety", [saved_turn(summary="s" * 5000)], 16384, 4096)
    context.messages.append({"role": "user", "content": "Question"})
    before = context.fit([])["estimated_input_tokens"]
    usage = context.fit([], force=True)
    assert usage["estimated_input_tokens"] < before * 0.7


@pytest.mark.parametrize("model", [Settings, AppSettingsUpdate])
@pytest.mark.parametrize(
    "values",
    [
        {"context_window_tokens": 4000},
        {"max_output_tokens": 0},
        {"context_window_tokens": 8192, "max_output_tokens": 7680},
        {"context_window_tokens": 4096, "max_output_tokens": 4096},
    ],
)
def test_context_options_reject_invalid_budgets(model, values):
    with pytest.raises(ValidationError):
        model(**values)


def test_compact_request_defaults_off_and_is_strict():
    assert not ResearchRequest(model="test", question="Question").compact_context
    assert ResearchRequest(model="test", question="Question", compact_context=True).compact_context
    with pytest.raises(ValidationError):
        ResearchRequest(model="test", question="Question", unrelated=True)
