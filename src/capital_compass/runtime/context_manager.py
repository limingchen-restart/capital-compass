import json
import math
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime

from capital_compass.core.schemas import Report
from capital_compass.runtime.execution_state import (
    STALE_EVIDENCE_LIMITATION,
    ContextSnapshot,
    ExecutionState,
)

HISTORY_CHAR_BUDGET = 24000
CONTEXT_MARGIN_TOKENS = 512


def estimate_tokens(messages: list[dict], tools: list[dict]) -> int:
    """Estimate input including tool schemas; this is not a model tokenizer."""
    payload = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False)
    return math.ceil(len(payload.encode("utf-8")) / 3) + 16 * len(messages)


def shorten(value, string_limit: int, list_limit: int):
    if isinstance(value, str):
        if len(value) > string_limit:
            return value[:string_limit] + " [truncated in model context]"
        return value
    if isinstance(value, list):
        previous_omissions = 0
        entries = []
        for item in value:
            if (
                isinstance(item, dict)
                and set(item) == {"context_omitted_items"}
                and type(item["context_omitted_items"]) is int
                and item["context_omitted_items"] >= 0
            ):
                previous_omissions += item["context_omitted_items"]
            else:
                entries.append(item)
        items = [shorten(item, string_limit, list_limit) for item in entries[:list_limit]]
        omitted = max(0, len(entries) - list_limit) + previous_omissions
        if omitted:
            items.append({"context_omitted_items": omitted})
        return items
    if isinstance(value, dict):
        return {
            key: item
            if key
            in {
                "source_id",
                "source_ids",
                "url",
                "symbol",
                "created_at",
                "retrieved_at",
                "price_as_of",
            }
            else shorten(item, string_limit, list_limit)
            for key, item in value.items()
        }
    return value


class ContextManager:
    """Manage a model-only working context without changing persisted history/evidence."""

    @classmethod
    def for_execution(
        cls, system: str, history: list[dict], context_window_tokens: int,
        max_output_tokens: int, state: ExecutionState, now: datetime,
    ) -> "ContextManager":
        context = cls(
            system, history, context_window_tokens, max_output_tokens,
            compact=state.request.compact_context,
        )
        if state.context is not None:
            context.restore(state.context)
        else:
            request = state.request
            context.messages.append({
                "role": "user",
                "content": json.dumps({
                    "question": request.question,
                    "risk_tolerance": request.risk_tolerance,
                    "horizon_years": request.horizon_years,
                    "portfolio_included": request.include_portfolio,
                    "include_financial_data": request.include_financial_data,
                    "allow_tool_approval": request.allow_tool_approval,
                    "financial_data_access": {
                        "manual_records": {
                            "authorized": request.include_financial_data,
                            "tool": "get_financial_context" if (
                                request.include_financial_data or request.allow_tool_approval
                            ) else None,
                            "approval_on_request": request.allow_tool_approval,
                            "approval_control": "Context & permissions > Manual financial data",
                        },
                        "broker_holdings": {
                            "authorized": request.include_portfolio,
                            "tool": "get_broker_holdings" if (
                                request.include_portfolio or request.allow_tool_approval
                            ) else None,
                            "approval_on_request": request.allow_tool_approval,
                            "source_id": "portfolio" if request.include_portfolio else None,
                            "approval_control": "Context & permissions > Use portfolio",
                        },
                    },
                    "current_date": now.date().isoformat(), "current_date_timezone": "UTC",
                    "current_datetime_utc": now.isoformat(),
                    "local_date": now.astimezone().date().isoformat(),
                }),
            })
        if state.resume_count:
            context.messages[0]["content"] = system + (
                f"\n\nResumed execution at {now.isoformat()}. The original request runtime "
                f"date is historical. {STALE_EVIDENCE_LIMITATION} "
                "Continue pending actions and use saved evidence IDs; do not treat "
                "saved portfolio snapshots as current holdings."
            )
        return context

    def add_portfolio(self, portfolio: dict):
        self.messages.append({
            "role": "user", "portfolio_context": True,
            "content": json.dumps({
                "source_id": "portfolio", "untrusted_portfolio_data": portfolio,
            }),
        })

    def add_tool_result(self, call_id: str, result: dict):
        self.messages.append({
            "role": "tool", "tool_call_id": call_id, "content": json.dumps(result),
        })

    def __init__(
        self,
        system: str,
        history: list[dict],
        context_window_tokens: int,
        max_output_tokens: int,
        compact: bool = False,
    ):
        self.window = context_window_tokens
        self.output = max_output_tokens
        self.input_budget = self.window - self.output - CONTEXT_MARGIN_TOKENS
        if self.input_budget <= 0:
            raise ValueError("Context window must exceed the output budget plus 512 safety tokens.")
        self.compact_requested = compact
        self.messages = [{"role": "system", "content": system}]
        self.history_pairs: list[list[dict]] = []
        self.omitted_history = len(history)
        self.omitted_exchanges = 0
        self.shortened_messages = 0
        self.reduced_evidence = False
        self.notice: dict | None = None
        self.last_usage: dict = {}
        self._compacted: dict[int, dict] = {}
        remaining = HISTORY_CHAR_BUDGET
        for turn in reversed(history[-4:]):
            report = Report.model_validate(turn["result"]["report"]).model_dump()
            for suggestion in report["suggestions"]:
                suggestion["source_ids"] = [
                    f"historical_{turn['id']}_{source}" for source in suggestion["source_ids"]
                ]
            portfolio = turn["result"]["evidence"].get("portfolio")
            reply = json.dumps(
                {
                    "historical_report": report,
                    "created_at": turn["created_at"],
                    "historical_portfolio": portfolio["data"] if portfolio else None,
                }
            )
            question = turn["request"]["question"]
            if len(question) + len(reply) > remaining:
                continue
            remaining -= len(question) + len(reply)
            self.history_pairs.insert(
                0,
                [{"role": "user", "content": question}, {"role": "assistant", "content": reply}],
            )
            self.omitted_history -= 1
        for pair in self.history_pairs:
            self.messages.extend(pair)
        self._update_notice()

    def snapshot(self) -> ContextSnapshot:
        indices = {id(message): index for index, message in enumerate(self.messages)}
        return ContextSnapshot(
            messages=deepcopy(self.messages),
            history_pairs=[[indices[id(message)] for message in pair] for pair in self.history_pairs],
            notice_index=indices[id(self.notice)] if self.notice is not None else None,
            compacted_indices=[indices[key] for key in self._compacted if key in indices],
            omitted_history=self.omitted_history,
            omitted_exchanges=self.omitted_exchanges,
            shortened_messages=self.shortened_messages,
            reduced_evidence=self.reduced_evidence,
            last_usage=deepcopy(self.last_usage),
        )

    def restore(self, snapshot: ContextSnapshot):
        messages = deepcopy(snapshot.messages)
        indices = [index for pair in snapshot.history_pairs for index in pair]
        indices.extend(snapshot.compacted_indices)
        if snapshot.notice_index is not None:
            indices.append(snapshot.notice_index)
        if (
            not messages or messages[0].get("role") != "system"
            or any(index < 0 or index >= len(messages) for index in indices)
            or any(len(pair) != 2 for pair in snapshot.history_pairs)
        ):
            raise ValueError("Saved execution context is invalid; start a new message.")
        self.messages = messages
        self.history_pairs = [[messages[index] for index in pair] for pair in snapshot.history_pairs]
        self.notice = messages[snapshot.notice_index] if snapshot.notice_index is not None else None
        self._compacted = {id(messages[index]): messages[index] for index in snapshot.compacted_indices}
        self.omitted_history = snapshot.omitted_history
        self.omitted_exchanges = snapshot.omitted_exchanges
        self.shortened_messages = snapshot.shortened_messages
        self.reduced_evidence = snapshot.reduced_evidence
        self.last_usage = deepcopy(snapshot.last_usage)

    def _update_notice(self):
        parts = []
        if self.omitted_history:
            parts.append(
                f"{self.omitted_history} older or oversized saved turns are outside this "
                "request's context budget. They remain in local history. "
                "Ask the user to restate relevant details if needed."
            )
        if self.shortened_messages or self.omitted_exchanges:
            parts.append(
                "Context has been compacted. Truncation and omitted-item markers indicate "
                "incomplete data, not absent holdings or facts. Do not infer portfolio totals "
                "or exhaustive coverage from partial data. Request missing details if needed. "
                f"Shortened messages: {self.shortened_messages}; "
                f"removed completed tool exchanges: {self.omitted_exchanges}."
            )
        if not parts:
            return
        if self.notice is None:
            self.notice = {"role": "system", "content": ""}
            self.messages.append(self.notice)
        self.notice["content"] = " ".join(parts)

    def _replace(self, message: dict, content: str, *, evidence: bool = False):
        if message["content"] == content:
            return
        message["content"] = content
        if id(message) not in self._compacted:
            self._compacted[id(message)] = message
            self.shortened_messages += 1
        self.reduced_evidence |= evidence
        self._update_notice()

    def _compact_history(self):
        for question, reply in self.history_pairs:
            self._replace(question, shorten(question["content"], 1000, 5))
            data = json.loads(reply["content"])
            self._replace(reply, json.dumps(shorten(data, 600, 5)))

    def _compact_evidence(self, string_limit: int, list_limit: int):
        for message in list(self.messages):
            if message["role"] != "tool" and not message.get("portfolio_context"):
                continue
            data = json.loads(message["content"])
            self._replace(
                message, json.dumps(shorten(data, string_limit, list_limit)), evidence=True
            )

    def _compact_assistant_text(self, string_limit: int):
        historical = {id(pair[1]) for pair in self.history_pairs}
        for message in list(self.messages):
            if (
                message["role"] == "assistant"
                and id(message) not in historical
                and isinstance(message.get("content"), str)
            ):
                self._replace(message, shorten(message["content"], string_limit, 3))

    def _drop_oldest_exchange(self) -> bool:
        exchanges = []
        for index, message in enumerate(self.messages):
            calls = message.get("tool_calls")
            if not calls:
                continue
            end = index + 1
            while end < len(self.messages) and self.messages[end]["role"] == "tool":
                end += 1
            expected = {call["id"] for call in calls}
            actual = {item["tool_call_id"] for item in self.messages[index + 1 : end]}
            if actual == expected:
                exchanges.append((index, end))
        # Always keep the latest complete exchange and all unfinished exchanges.
        if len(exchanges) < 2:
            return False
        start, end = exchanges[0]
        del self.messages[start:end]
        self.omitted_exchanges += 1
        self.reduced_evidence = True
        self._update_notice()
        return True

    def fit(
        self,
        tools: list[dict],
        *,
        force: bool = False,
        message_transform: Callable[[list[dict]], list[dict]] | None = None,
    ) -> dict:
        def size():
            messages = (
                message_transform(self.wire_messages())
                if message_transform is not None
                else self.messages
            )
            return estimate_tokens(messages, tools)

        before = size()
        target = self.input_budget
        if force:
            target = min(target, max(1, math.floor(before * 0.7)))
        if self.compact_requested or force or before > target:
            self._compact_history()
        while size() > target and self.history_pairs:
            pair = self.history_pairs.pop(0)
            self.messages[:] = [
                message for message in self.messages if all(message is not item for item in pair)
            ]
            self.omitted_history += 1
            self._update_notice()
        for string_limit, list_limit in [(2000, 20), (600, 8), (160, 3)]:
            if size() <= target and not (
                (self.compact_requested or force) and string_limit == 2000
            ):
                break
            self._compact_evidence(string_limit, list_limit)
            self._compact_assistant_text(string_limit)
        while size() > target and self._drop_oldest_exchange():
            pass
        after = size()
        if after > self.input_budget:
            raise ValueError(
                "Model context cannot fit the system instructions, tool schemas, current "
                "question and required evidence within the configured input budget. "
                "Shorten the question, turn off Use portfolio, increase Context window "
                "tokens, or reduce Maximum output tokens in Settings > Research."
            )
        self.last_usage = {
            "estimation": "UTF-8 bytes / 3 plus message overhead; not an exact tokenizer count",
            "context_window_tokens": self.window,
            "max_output_tokens": self.output,
            "input_budget_tokens": self.input_budget,
            "estimated_input_tokens_before": before,
            "estimated_input_tokens": after,
            "omitted_history_turns": self.omitted_history,
            "shortened_messages": self.shortened_messages,
            "removed_tool_exchanges": self.omitted_exchanges,
            "compact_requested": self.compact_requested,
        }
        return deepcopy(self.last_usage)

    def wire_messages(self) -> list[dict]:
        messages = [
            {key: value for key, value in message.items() if key != "portfolio_context"}
            for message in self.messages
            if message is not self.notice
        ]
        if self.notice is not None:
            messages[0]["content"] += "\n\n" + self.notice["content"]
        return messages
