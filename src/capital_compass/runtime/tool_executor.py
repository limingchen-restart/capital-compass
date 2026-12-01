"""Bounded read-only execution with validated dependencies and transient retries."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal

import httpx
from pydantic import Field, JsonValue, ValidationError
from yfinance.exceptions import YFException

from capital_compass.configuration.config import Settings
from capital_compass.core.errors import upstream_message
from capital_compass.core.schemas import (
    EmptyArgs,
    QuoteArgs,
    Report,
    SearchArgs,
    StrictModel,
    validation_feedback,
)
from capital_compass.data.finance import Goal, Lot, Profile
from capital_compass.integrations import tools
from capital_compass.integrations.brokers import Broker
from capital_compass.runtime.cancellation import RunControl
from capital_compass.runtime.context_manager import ContextManager
from capital_compass.runtime.execution_state import (
    STALE_EVIDENCE_LIMITATION,
    ApprovalScope,
    ExecutionState,
    ToolApproval,
)
from capital_compass.runtime.skill_manager import SkillArgs, SkillManager

if TYPE_CHECKING:
    from capital_compass.services.financial_tools import FinancialTools

logger = logging.getLogger(__name__)


def definition(name: str, description: str, schema: type[StrictModel]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name, "description": description, "parameters": schema.model_json_schema(),
        },
    }


class ClarificationArgs(StrictModel):
    question: str = Field(min_length=1, max_length=2000)
    missing_fields: list[str] = Field(min_length=1, max_length=20)


@dataclass(frozen=True)
class ToolResult:
    kind: Literal["observation", "skill_loaded", "report", "clarification", "error", "approval"]
    result: dict


class ReadPlanStep(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    tool: str = Field(min_length=1, max_length=100)
    arguments: dict[str, JsonValue]
    depends_on: list[str] = Field(default_factory=list, max_length=8)


class ReadPlanArgs(StrictModel):
    steps: list[ReadPlanStep] = Field(min_length=1, max_length=8)


@dataclass(frozen=True)
class ReadOperation:
    id: str
    execute: Callable[[], dict]
    depends_on: tuple[str, ...] = ()
    manages_budget: bool = False


def execute_read(operation: Callable[[], dict], control: RunControl | None = None) -> dict:
    control = control or RunControl()
    for attempt in range(2):
        control.check()
        try:
            return control.call(operation, timeout_seconds=45)
        except httpx.HTTPError as exc:
            retryable = isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)) or (
                isinstance(exc, httpx.HTTPStatusError) and
                exc.response.status_code in {429, 500, 502, 503, 504}
            )
            if not retryable or attempt == 1:
                raise
            if control.cancelled.wait(0.2):
                control.check()
    raise RuntimeError("Read-only retry budget exhausted.")


class ReadExecutor:
    @staticmethod
    def validate(operations: list[ReadOperation]):
        if not 1 <= len(operations) <= 8:
            raise ValueError("A read batch must contain between one and eight operations.")
        pending = {operation.id: operation for operation in operations}
        if len(pending) != len(operations):
            raise ValueError("Read operation IDs must be unique.")
        if any(set(operation.depends_on) - pending.keys() for operation in operations):
            raise ValueError("Read operation references an unknown dependency.")
        resolved = set()
        while len(resolved) < len(pending):
            ready = {key for key, value in pending.items()
                     if key not in resolved and set(value.depends_on) <= resolved}
            if not ready:
                raise ValueError("Read operation dependencies contain a cycle.")
            resolved.update(ready)

    def execute(self, operations: list[ReadOperation], control: RunControl | None = None) -> dict:
        self.validate(operations)
        pending = {operation.id: operation for operation in operations}
        results = {}
        pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="financial-read")
        try:
            while pending:
                if control:
                    control.check()
                ready = [operation for operation in pending.values()
                         if set(operation.depends_on) <= results.keys()]
                futures = {
                    operation.id: (
                        pool.submit(operation.execute) if operation.manages_budget else
                        pool.submit(execute_read, operation.execute, control)
                    )
                    for operation in ready
                }
                for operation in ready:
                    results[operation.id] = futures[operation.id].result()
                    del pending[operation.id]
            return results
        finally:
            pool.shutdown(wait=False, cancel_futures=True)


class ToolExecutor:
    def __init__(self, settings: Settings, financial: FinancialTools, skills: SkillManager):
        self.settings = settings
        self.financial = financial
        self.skills = skills

    def definitions(self, state: ExecutionState) -> list[dict]:
        available = [
            definition(
                "yahoo_quote",
                "Get the latest available historical close, including on weekends/holidays. "
                "No price date is required.", QuoteArgs,
            ),
            definition("submit_report", "Finish research with evidence-backed suggestions.", Report),
            definition("load_skill", "Load a skill's instructions and specialized tools. "
                       "Financial-profile reads profile/goals; portfolio-analysis calculates "
                       "holdings and allocation.", SkillArgs),
            definition("ask_user", "Ask for financial inputs still missing after retrieval, "
                       "retrieval failure or denied access. With dynamic approvals, request "
                       "protected tools directly rather than asking to enable checkboxes.",
                       ClarificationArgs),
            definition("execute_read_plan", "Execute a validated read-only dependency plan.",
                       ReadPlanArgs),
        ]
        if state.request.consent_search or state.request.allow_tool_approval:
            available.append(definition(
                "web_search", "Search public information by ticker and financial topic.", SearchArgs,
            ))
        if state.request.include_financial_data or state.request.allow_tool_approval:
            tool = self.financial.tools["get_financial_context"]
            available.append(definition("get_financial_context", tool.description, tool.schema))
        if state.request.include_portfolio or state.request.allow_tool_approval:
            available.append(definition(
                "get_broker_holdings", "Retrieve broker holdings, requiring user approval "
                "unless preapproved. Reuses this turn's snapshot if already fetched. Does not supply "
                "manual records or financial goals.", EmptyArgs,
            ))
        for name in self.skills.tool_names(
            state.loaded_skills,
            state.request.include_financial_data or state.request.allow_tool_approval,
            self.financial.tools,
        ):
            tool = self.financial.tools[name]
            available.append(definition(name, tool.description, tool.schema))
        return available

    def can_finalize(self, state: ExecutionState) -> bool:
        if state.market_tool_attempted:
            return True
        if self.skills.requires_market(state.loaded_skills):
            return False
        return any(
            (item["tool"] in self.financial.tools
             and item["tool"] != "get_previous_recommendations")
            or (item["tool"] == "execute_read_plan" and any(
                planned["tool"] != "get_previous_recommendations"
                for planned in item["data"]["plan"]["steps"]
            ))
            for item in state.evidence.values()
        )

    def broker_holdings(
        self, state: ExecutionState, control: RunControl | None = None, *, approved: bool = False,
    ) -> dict:
        if not state.request.include_portfolio and not approved:
            raise ValueError("Broker holdings access requires explicit consent.")
        broker = Broker(self.settings)
        return broker.holdings() if control is None else control.call(broker.holdings)

    def execute_financial(
        self, name: str, raw: dict, personal: bool, control: RunControl | None = None,
    ) -> dict:
        tool = self.financial.tools[name]
        if tool.personal and not personal:
            raise ValueError("Manual financial data access requires explicit consent.")
        args = tool.schema.model_validate(raw)
        if name == "calculate_portfolio":
            return self.financial.portfolio(args, control)
        return execute_read(partial(tool.operation, args), control)

    def _read_plan_operations(
        self, raw: dict, authorized: set[str], personal: bool, control: RunControl | None,
    ) -> tuple[ReadPlanArgs, list[ReadOperation]]:
        plan = ReadPlanArgs.model_validate(raw)
        for planned in plan.steps:
            if planned.tool not in self.financial.tools or planned.tool not in authorized:
                raise ValueError("Read plan requested an unavailable financial tool.")
            self.financial.tools[planned.tool].schema.model_validate(planned.arguments)
        operations = [
            ReadOperation(
                planned.id,
                partial(self.execute_financial, planned.tool, planned.arguments,
                        personal, control),
                tuple(planned.depends_on), manages_budget=True,
            ) for planned in plan.steps
        ]
        ReadExecutor.validate(operations)
        return plan, operations

    def _read_plan(
        self, raw: dict, authorized: set[str], state: ExecutionState, control: RunControl | None,
        personal: bool,
    ) -> dict:
        plan, operations = self._read_plan_operations(raw, authorized, personal, control)
        if any(self.financial.tools[planned.tool].market for planned in plan.steps):
            state.market_tool_attempted = True
        return {
            "plan": plan.model_dump(mode="json"),
            "results": ReadExecutor().execute(operations, control),
        }

    @staticmethod
    def approved(call: dict, state: ExecutionState, scope: str) -> bool:
        approval = state.tool_approval
        return (
            approval is not None and approval.decision == "approved"
            and approval.call == call and scope in approval.scopes
        )

    def prepare_approval(
        self, call: dict, available: list[dict], state: ExecutionState,
        notify: Callable[[str, str], None],
    ) -> ToolResult | None:
        if not state.request.allow_tool_approval:
            return None
        name = call["function"]["name"]
        authorized = {tool["function"]["name"] for tool in available}
        if name not in authorized:
            return None
        try:
            scopes: list[ApprovalScope] = []
            if name == "get_broker_holdings":
                EmptyArgs.model_validate_json(call["function"]["arguments"])
                if not state.request.include_portfolio:
                    scopes.append("broker_holdings")
            elif name == "web_search":
                SearchArgs.model_validate_json(call["function"]["arguments"])
                if not state.request.consent_search:
                    scopes.append("web_search")
            elif name == "execute_read_plan":
                plan, _ = self._read_plan_operations(
                    json.loads(call["function"]["arguments"]), authorized, False, None,
                )
                if not state.request.include_financial_data and any(
                    self.financial.tools[step.tool].personal for step in plan.steps
                ):
                    scopes.append("manual_financial_data")
            elif name in self.financial.tools and self.financial.tools[name].personal:
                self.financial.tools[name].schema.model_validate_json(call["function"]["arguments"])
                if not state.request.include_financial_data:
                    scopes.append("manual_financial_data")
            if not scopes:
                return None
            fingerprint = {
                "tool": name, "arguments": json.loads(call["function"]["arguments"]),
                "scopes": scopes,
            }
            approval = state.tool_approval
            if approval is not None:
                if approval.call != call or approval.scopes != scopes:
                    raise ValueError("Approval does not match this exact tool call.")
                if approval.decision == "approved":
                    return None
                if approval.decision == "denied":
                    if fingerprint not in state.denied_tool_calls:
                        state.denied_tool_calls.append(fingerprint)
                    raise ValueError(
                        "User denied this tool call. No protected operation was executed. "
                        "Do not repeat this call; replan with allowed sources or ask for missing inputs."
                    )
            elif fingerprint in state.denied_tool_calls:
                raise ValueError("User already denied this tool call. Replan without repeating it.")
            else:
                state.tool_approval = ToolApproval(call=deepcopy(call), scopes=scopes)
            pending = state.tool_approval
            if pending is None:
                raise ValueError("Tool approval request is missing.")
            return ToolResult("approval", pending.model_dump())
        except (ValueError, ValidationError) as exc:
            return self._error(name, exc, state, notify)

    @staticmethod
    def financial_inputs(state: ExecutionState) -> tuple[Profile | None, list[Goal], list[Lot]]:
        profile: Profile | None = None
        goals: list[Goal] = []
        lots: dict[str, Lot] = {}
        for source in state.evidence.values():
            data = source["data"]
            reads = [(source["tool"], data)]
            if source["tool"] == "execute_read_plan":
                reads = [
                    (step["tool"], data["results"][step["id"]]) for step in data["plan"]["steps"]
                ]
            for name, retrieved in reads:
                if name in {"get_financial_context", "get_financial_profile"}:
                    profile = (
                        Profile.model_validate(retrieved["profile"])
                        if retrieved["profile"] is not None else None
                    )
                if name in {"get_financial_context", "get_financial_goals"}:
                    goals = [Goal.model_validate(goal) for goal in retrieved["goals"]]
                if name in {"get_financial_context", "get_holding"}:
                    for raw in retrieved["lots"]:
                        lot = Lot.model_validate(raw)
                        lots[lot.id] = lot
        return profile, goals, list(lots.values())

    @staticmethod
    def reviewed_tools(state: ExecutionState) -> set[str]:
        reviewed = {item["tool"] for item in state.evidence.values()}
        for item in state.evidence.values():
            if item["tool"] == "execute_read_plan":
                reviewed.update(planned["tool"] for planned in item["data"]["plan"]["steps"])
        if "get_financial_context" in reviewed:
            reviewed.update({"get_financial_profile", "get_financial_goals"})
        return reviewed

    def validate_clarification(self, raw: dict, state: ExecutionState) -> dict:
        clarification = ClarificationArgs.model_validate(raw)
        reviewed = self.reviewed_tools(state)
        if (
            state.request.include_financial_data
            and not any("manual_financial_data" in denied["scopes"]
                        for denied in state.denied_tool_calls)
            and not state.financial_context_attempted
            and "get_financial_context" not in reviewed
            and not {"get_financial_profile", "get_financial_goals", "calculate_portfolio"} <= reviewed
        ):
            raise ValueError(
                "Before asking the user for financial inputs, request the "
                "get_financial_context tool to read saved holdings, profile and goals. "
                "Then calculate allocation with portfolio-analysis if needed. Ask only for "
                "inputs still missing, or explain a retrieval failure."
            )
        return clarification.model_dump()

    def validate_report(self, raw: dict, state: ExecutionState, context: ContextManager) -> Report:
        report = Report.model_validate(raw)
        reviewed = self.reviewed_tools(state)
        if not self.can_finalize(state):
            raise ValueError(
                "Report rejected: first call yahoo_quote or an authorized web_search. "
                "The runtime date is not a future price request; use the latest available "
                "trading session. Do not claim data is unavailable without trying the tools."
            )
        for suggestion in report.suggestions:
            if any(source not in state.evidence for source in suggestion.source_ids):
                raise ValueError("Report cited unknown or failed evidence.")
        for fact in report.facts:
            if any(source not in state.evidence for source in fact.source_ids):
                raise ValueError("Fact cited unknown or failed evidence.")
        if (state.loaded_skills or "get_financial_context" in reviewed) and not (
            report.facts and report.analysis and report.recommendation and report.alternatives
            and report.risks and report.confidence and report.data_as_of
        ):
            raise ValueError(
                "Financial and skill reports require cited facts, analysis, recommendation, alternatives, "
                "risks, confidence and data_as_of. List all unverified inputs under assumptions."
            )
        if any(suggestion.action in {"consider_buy", "consider_sell"}
               for suggestion in report.suggestions):
            if "buy-sell-advisor" not in state.loaded_skills:
                raise ValueError("Load buy-sell-advisor before personalized buy/sell conclusions, "
                                 "or use research actions.")
            if not state.request.include_financial_data and not state.request.allow_tool_approval:
                raise ValueError("Ask for authorized personal financial inputs first.")
            if not {
                "get_financial_profile", "get_financial_goals", "calculate_portfolio",
            } <= reviewed:
                raise ValueError("Retrieve profile/goals and calculate portfolio before "
                                 "personalized buy/sell conclusions.")
            profile, goals, retrieved_lots = self.financial_inputs(state)
            if not goals or profile is None or any(value is None for value in (
                profile.jurisdiction, profile.filing_status, profile.monthly_income,
                profile.monthly_expenses, profile.risk_tolerance,
            )):
                raise ValueError("Material personal inputs are missing; call ask_user.")
            for suggestion in report.suggestions:
                if suggestion.action == "consider_sell":
                    lots = [lot for lot in retrieved_lots
                            if lot.symbol.upper() == suggestion.symbol.upper()]
                    if not lots or any(lot.cost_per_share is None for lot in lots):
                        raise ValueError("Sell analysis needs acquisition lots and cost basis; "
                                         "call ask_user.")
        for source in state.evidence.values():
            if source["data"].get("data_quality") == "stale":
                report.limitations.append(
                    "A cited market quote is stale; verify its price_as_of before acting."
                )
        if context.reduced_evidence:
            report.limitations.append(
                "Some evidence was shortened or omitted from the model context; "
                "the model did not review all saved evidence or holdings."
            )
        if state.resume_count:
            report.limitations.append(STALE_EVIDENCE_LIMITATION)
        return report

    def execute(
        self, call: dict, available: list[dict], source_id: str, state: ExecutionState,
        context: ContextManager, notify: Callable[[str, str], None],
        control: RunControl | None = None,
    ) -> ToolResult:
        name = call["function"]["name"]
        authorized = {tool["function"]["name"] for tool in available}
        approval_result = self.prepare_approval(call, available, state, notify)
        if approval_result is not None:
            return approval_result
        personal = state.request.include_financial_data or self.approved(
            call, state, "manual_financial_data",
        )
        try:
            raw = json.loads(call["function"]["arguments"])
            if name not in authorized:
                raise ValueError("Tool is unavailable or not authorized in this step.")
            if name == "ask_user":
                return ToolResult("clarification", self.validate_clarification(raw, state))
            if name == "submit_report":
                state.report_attempts += 1
                notify("report", "Validating the report and its evidence citations.")
                report = self.validate_report(raw, state, context)
                return ToolResult("report", {"report": report.model_dump()})
            if name == "load_skill":
                data = self.skills.load(raw, state, self.financial.tools)
            elif name == "execute_read_plan":
                data = self._read_plan(raw, authorized, state, control, personal)
            elif name in self.financial.tools:
                notify("tool", f"Running {name}.")
                self.financial.tools[name].schema.model_validate(raw)
                if name == "get_financial_context" and personal:
                    state.financial_context_attempted = True
                if self.financial.tools[name].market:
                    state.market_tool_attempted = True
                data = self.execute_financial(name, raw, personal, control)
            elif name == "get_broker_holdings":
                EmptyArgs.model_validate(raw)
                broker_approved = self.approved(call, state, "broker_holdings")
                if not state.request.include_portfolio and not broker_approved:
                    raise ValueError("Broker holdings access requires explicit consent.")
                notify("tool", "Reading the authorized broker holdings snapshot.")
                if "portfolio" not in state.evidence:
                    notify("tool", "Fetching the authorized broker holdings.")
                    state.evidence["portfolio"] = {
                        "tool": "broker_holdings",
                        "data": self.broker_holdings(state, control, approved=broker_approved),
                    }
                notify("tool_complete", "Authorized broker holdings snapshot received.")
                return ToolResult("observation", {
                    "source_id": "portfolio", "data": state.evidence["portfolio"]["data"],
                })
            elif name == "yahoo_quote":
                args = QuoteArgs.model_validate(raw)
                notify("tool", "Fetching the latest available Yahoo Finance close.")
                state.market_tool_attempted = True
                data = tools.quote(args.symbol) if control is None else control.call(
                    partial(tools.quote, args.symbol)
                )
            elif name == "web_search" and (
                state.request.consent_search or self.approved(call, state, "web_search")
            ):
                args = SearchArgs.model_validate(raw)
                notify("tool", "Searching public financial information with Tavily.")
                state.market_tool_attempted = True
                query = f"{args.symbol} {args.topic}"
                data = tools.search(self.settings, query) if control is None else control.call(
                    partial(tools.search, self.settings, query)
                )
            else:
                EmptyArgs.model_validate(raw)
                raise ValueError("Tool is unavailable or not authorized.")
            if name != "load_skill":
                state.evidence[source_id] = {"tool": name, "data": data}
                if name == "yahoo_quote":
                    self.financial.store.append("market_snapshot", data)
            notify("tool_complete", f"Research evidence received from {name}.")
            return ToolResult(
                "skill_loaded" if name == "load_skill" else "observation",
                {"data": data} if name == "load_skill" else {"source_id": source_id, "data": data},
            )
        except (ValueError, ValidationError, httpx.HTTPError, YFException, TimeoutError) as exc:
            return self._error(name, exc, state, notify)

    def _error(
        self, name: str, exc: Exception, state: ExecutionState,
        notify: Callable[[str, str], None],
    ) -> ToolResult:
        safe_name = name if name in {
            "yahoo_quote", "web_search", "submit_report", "load_skill", "ask_user",
            "execute_read_plan", "get_broker_holdings",
        } | self.financial.tools.keys() else "unavailable"
        if isinstance(exc, ValidationError):
            issues = validation_feedback(
                exc, set(self.financial.tools[name].schema.model_fields)
                if name in self.financial.tools else None,
            )
            logger.warning(
                "run=%s tool=%s error_type=ValidationError fields=%s types=%s",
                state.run_id, safe_name, [issue["field"] for issue in issues],
                [issue["type"] for issue in issues],
            )
            result = {
                "error": "Invalid tool arguments. Correct the listed fields and retry this "
                "tool; do not repeat the same invalid arguments.",
                "error_type": "ValidationError", "validation_issues": issues,
            }
            if name == "submit_report":
                state.last_report_issues = issues
        else:
            logger.warning(
                "run=%s tool=%s error_type=%s", state.run_id, safe_name, type(exc).__name__,
            )
            result = {
                "error": upstream_message(exc, self.settings) if isinstance(exc, httpx.HTTPError)
                else str(exc) if name in {
                    "submit_report", "execute_read_plan", "ask_user", "get_broker_holdings",
                    "web_search",
                }
                or name in self.financial.tools else "Tool or report validation failed.",
                "error_type": type(exc).__name__,
            }
        if name == "submit_report":
            result["valid_source_ids"] = list(state.evidence)
            result["repair_instruction"] = (
                "Correct the reported validation error. Cite only valid_source_ids from this "
                "feedback, and only for claims actually supported by that evidence. Never "
                "invent source IDs or relabel unsupported portfolio claims as market evidence. "
                "Remove unsupported claims or retrieve the missing evidence through an "
                "available tool, requesting approval when needed. If valid_source_ids is empty, "
                "retrieve evidence before submitting another report."
            )
        state.tool_errors.append({"tool": safe_name, **result})
        notify(
            "retry", f"{safe_name} failed or returned invalid data; sending repair feedback "
            "to the model.",
        )
        return ToolResult("error", result)
