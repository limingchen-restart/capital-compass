"""Agent loop and coordination of planning, execution, context and checkpoints."""

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

import httpx

from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import Report, ResearchRequest
from capital_compass.data.finance import FinanceStore
from capital_compass.data.history import History
from capital_compass.runtime.cancellation import RunControl
from capital_compass.runtime.checkpoint_store import CheckpointStore
from capital_compass.runtime.context_manager import ContextManager
from capital_compass.runtime.execution_state import (
    STALE_EVIDENCE_LIMITATION,
    ExecutionConfig,
    ExecutionError,
    ExecutionPhase,
    ExecutionState,
)
from capital_compass.runtime.planner import SYSTEM, Planner
from capital_compass.runtime.skill_manager import SkillManager
from capital_compass.runtime.tool_executor import ToolExecutor, ToolResult
from capital_compass.services.financial_tools import FinancialTools

logger = logging.getLogger(__name__)


class AgentOrchestrator:
    def __init__(self, settings: Settings, finance_store: FinanceStore | None = None):
        self.settings = settings
        self.finance_store = finance_store or FinanceStore(
            History(settings.history_db_path, recover_pending=False)
        )

    def run(
        self, request: ResearchRequest, history: list[dict] | None = None,
        progress: Callable[[str, str], None] | None = None, control: RunControl | None = None,
        *, checkpoint: Callable[[ExecutionState], None] | None = None,
        resume: ExecutionState | None = None, checkpoint_store: CheckpointStore | None = None,
    ) -> dict:
        def notify(stage: str, message: str):
            if control is not None:
                control.check()
            if progress is not None:
                progress(stage, message)

        settings = self.settings
        if resume is not None:
            if resume.request != request or not resume.resumable:
                raise ValueError("Saved execution cannot resume with this request or budget.")
            settings = settings.model_copy(update=resume.config.model_dump())
        Planner.validate_request(settings, request)
        state = resume.model_copy(deep=True) if resume is not None else ExecutionState(
            request=request, structured_tools=True,
            config=ExecutionConfig(**{
                field: getattr(settings, field) for field in ExecutionConfig.model_fields
            }),
        )
        checkpoints = checkpoint_store or CheckpointStore()
        lifecycle = checkpoints.state_manager
        if resume is not None:
            lifecycle.recover_steps(state)
            lifecycle.transition(state, "running")
            state.resume_count += 1
            if state.result is not None:
                limitations = state.result["report"]["limitations"]
                if STALE_EVIDENCE_LIMITATION not in limitations:
                    limitations.append(STALE_EVIDENCE_LIMITATION)
                state.result["execution"]["resumed"] = True
                state.result["execution"]["resume_count"] = state.resume_count
                lifecycle.transition(state, "completed")
        checkpoints.checkpoint(state, checkpoint)
        if state.result is not None:
            return state.result
        skills = SkillManager()
        executor = ToolExecutor(settings, FinancialTools(self.finance_store, settings), skills)
        planner = Planner(settings, request)
        notify("preparing", "Checking the model connection and capabilities.")
        planner.validate_model(state, control)
        context = ContextManager.for_execution(
            SYSTEM + skills.prompt, history or [], planner.context_window_tokens,
            settings.max_output_tokens, state, datetime.now(UTC),
        )

        def persist(phase: ExecutionPhase):
            state.phase = phase
            state.context = context.snapshot()
            checkpoints.checkpoint(state, checkpoint)

        persist(state.phase)
        if request.include_portfolio and "portfolio" not in state.evidence:
            record = lifecycle.start_step(
                state, kind="tool", name="broker_holdings", iteration=0,
                logical_key="tool:portfolio",
            )
            persist(state.phase)
            notify("tool", "Fetching the authorized broker holdings.")
            try:
                portfolio = executor.broker_holdings(state, control)
            except (ValueError, httpx.HTTPError) as exc:
                lifecycle.finish_step(state, record, error=ExecutionError(
                    error_type=type(exc).__name__, message="Authorized portfolio retrieval failed.",
                    retryable=True,
                ))
                persist(state.phase)
                raise
            state.evidence["portfolio"] = {"tool": "broker_holdings", "data": portfolio}
            context.add_portfolio(portfolio)
            lifecycle.finish_step(
                state, record, result={"source_id": "portfolio", "data": portfolio},
            )
            persist(state.phase)
            notify("tool_complete", "Broker holdings received.")
        started = time.monotonic()
        pending = state.phase == "tools"
        persist("tools" if pending else "ready")
        first_step = state.steps_used - 1 if pending else state.steps_used
        for step in range(first_step, settings.max_agent_steps):
            available = executor.definitions(state)
            finalize = executor.can_finalize(state)
            if step == settings.max_agent_steps - 1 and finalize:
                available = [tool for tool in available
                             if tool["function"]["name"] == "submit_report"]
            if pending:
                available = [tool for tool in executor.definitions(state)
                             if tool["function"]["name"] in state.active_tools]
                calls = state.pending_calls
                pending = False
            else:
                calls = planner.decide_next_action(
                    step, available, state, context, lifecycle, persist, notify, control,
                    finalize=finalize,
                )
                if calls is None:
                    continue
                state.pending_calls = calls
                state.active_tools = [tool["function"]["name"] for tool in available]
                state.next_tool_index = 0
                lifecycle.schedule_tools(state, calls, step + 1)
                persist("tools")
                notify("model_complete", "Model response received; checking the requested actions.")
            for index in range(state.next_tool_index, len(calls)):
                call = calls[index]
                outcome = executor.prepare_approval(call, available, state, notify)
                if outcome is not None and outcome.kind == "approval":
                    lifecycle.transition(state, "waiting_approval")
                    persist("tools")
                    notify("waiting_approval", "Waiting for your approval before running the tool.")
                    return {
                        "status": "waiting_approval", "approval": outcome.result,
                        "run_id": state.run_id,
                    }
                record = lifecycle.start_step(
                    state, kind="tool", name=call["function"]["name"], iteration=step + 1,
                    logical_key=f"tool:{step + 1}:{index}",
                    input={"call_id": call["id"], "arguments": call["function"]["arguments"]},
                )
                persist("tools")
                if outcome is None:
                    outcome = executor.execute(
                        call, available, f"s{step + 1}_{index + 1}", state, context, notify, control,
                    )
                state.tool_approval = None
                if outcome.kind in {"report", "clarification"}:
                    completed = self._response(state, context, skills, outcome)
                    self.finance_store.append(
                        "recommendation" if outcome.kind == "report" else "clarification",
                        completed, record_id=state.run_id,
                    )
                    state.result = completed
                    if outcome.kind == "report":
                        state.tool_call_count += 1
                        logger.info(
                            "run=%s steps=%d duration=%.2f",
                            state.run_id, step + 1, time.monotonic() - started,
                        )
                    state.pending_calls = []
                    state.next_tool_index = 0
                    lifecycle.finish_step(state, record, result=outcome.result)
                    lifecycle.transition(state, "completed")
                    persist("completed")
                    return completed
                context.add_tool_result(call["id"], outcome.result)
                state.next_tool_index = index + 1
                state.tool_call_count += 1
                lifecycle.finish_step(
                    state, record, result=outcome.result,
                    error=ExecutionError(
                        error_type=outcome.result["error_type"], message=outcome.result["error"],
                        retryable=True,
                    ) if outcome.kind == "error" else None,
                )
                persist("tools")
            state.pending_calls = []
            state.next_tool_index = 0
            persist("ready")
        persist("exhausted")
        if state.last_report_issues:
            fields = ", ".join(
                f"{issue['field']} ({issue['type']})" for issue in state.last_report_issues
            )
            raise ValueError(
                "Research step limit reached: model could not produce a valid report. "
                f"Invalid fields: {fields}. Retry with a stronger tool-calling model."
            )
        raise ValueError(
            "Research step limit reached without a valid report. "
            f"Tool calls: {state.tool_call_count}; report attempts: {state.report_attempts}; "
            f"successful evidence sources: {len(state.evidence)}. "
            "The model did not finish an evidence-backed report within the configured steps."
        )

    @staticmethod
    def _response(
        state: ExecutionState, context: ContextManager, skills: SkillManager, outcome: ToolResult,
    ) -> dict:
        report = outcome.result["report"] if outcome.kind == "report" else Report(
            summary=outcome.result["question"], suggestions=[],
            limitations=["More user input is required before completing analysis."],
        ).model_dump()
        response = {
            "run_id": state.run_id, "created_at": datetime.now(UTC).isoformat(),
            "report": report, "evidence": state.evidence, "tool_errors": state.tool_errors,
            "context_usage": context.last_usage,
            "tool_protocol": "json" if state.structured_tools else "native",
            "execution": {
                "resumed": bool(state.resume_count), "resume_count": state.resume_count,
                "steps_used": state.steps_used, "max_steps": state.config.max_agent_steps,
            },
            "skills": skills.versions(state.loaded_skills),
        }
        if outcome.kind == "clarification":
            response["clarification"] = outcome.result
        else:
            response["disclaimer"] = (
                "Research only, not personalized financial advice. No trades are executed. "
                "Verify facts and suitability with a qualified adviser before acting."
            )
        return response
