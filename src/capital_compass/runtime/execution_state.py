from copy import deepcopy
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import Field, model_validator

from capital_compass.core.schemas import ResearchRequest, StrictModel

STALE_EVIDENCE_LIMITATION = (
    "This report resumed a saved execution. Checkpointed evidence was reused with its "
    "original timestamps and may be stale; it was not automatically refreshed."
)

ExecutionStatus = Literal[
    "running", "waiting_approval", "completed", "failed", "interrupted", "stopped",
]
ExecutionPhase = Literal[
    "preparing", "ready", "model_pending", "tools", "completed", "exhausted",
]
ApprovalScope = Literal["manual_financial_data", "broker_holdings", "web_search"]
StepStatus = Literal["pending", "running", "completed", "failed", "interrupted", "stopped", "skipped"]


class ExecutionError(StrictModel):
    error_type: str
    message: str
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    step_id: str | None = None
    retryable: bool = False


class PlanStage(StrictModel):
    id: Literal["research", "report"]
    title: str
    tools: list[str]
    depends_on: list[str] = Field(default_factory=list)


class PlanVersion(StrictModel):
    version: int = Field(ge=1)
    reason: str
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    tool_protocol: Literal["native", "json"]
    report_only: bool = False
    stages: list[PlanStage]


class ExecutionStep(StrictModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    logical_key: str
    iteration: int = Field(ge=0)
    attempt: int = Field(ge=1)
    plan_version: int = Field(ge=1)
    stage: Literal["research", "report"]
    kind: Literal["model", "tool"]
    name: str
    status: StepStatus = "pending"
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    started_at: str | None = None
    finished_at: str | None = None
    input: dict = Field(default_factory=dict)
    result: dict | None = None
    error: ExecutionError | None = None


class ExecutionConfig(StrictModel):
    ollama_base_url: str
    plaid_env: Literal["sandbox", "production"]
    context_window_tokens: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    max_agent_steps: int = Field(ge=2, le=20)
    model_timeout_seconds: int = Field(ge=30, le=3600)


class ContextSnapshot(StrictModel):
    messages: list[dict]
    history_pairs: list[list[int]]
    notice_index: int | None
    compacted_indices: list[int]
    omitted_history: int
    omitted_exchanges: int
    shortened_messages: int
    reduced_evidence: bool
    last_usage: dict


class ToolApproval(StrictModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    call: dict
    scopes: list[ApprovalScope] = Field(min_length=1)
    decision: Literal["pending", "approved", "denied"] = "pending"
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class ExecutionState(StrictModel):
    version: Literal[1] = 1
    run_id: str = Field(default_factory=lambda: str(uuid4()))
    request: ResearchRequest
    config: ExecutionConfig
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    phase: ExecutionPhase = "preparing"
    steps_used: int = Field(default=0, ge=0)
    context: ContextSnapshot | None = None
    evidence: dict = Field(default_factory=dict)
    loaded_skills: list[Literal[
        "financial-profile", "portfolio-analysis", "investment-research",
        "buy-sell-advisor", "retirement-planning", "financial-news",
    ]] = Field(default_factory=list)
    tool_errors: list[dict] = Field(default_factory=list)
    last_report_issues: list[dict] = Field(default_factory=list)
    market_tool_attempted: bool = False
    financial_context_attempted: bool = False
    tool_approval: ToolApproval | None = None
    denied_tool_calls: list[dict] = Field(default_factory=list)
    structured_tools: bool = False
    protocol_errors: int = 0
    tool_call_count: int = 0
    report_attempts: int = 0
    pending_calls: list[dict] = Field(default_factory=list)
    active_tools: list[str] = Field(default_factory=list)
    next_tool_index: int = 0
    resume_count: int = 0
    result: dict | None = None
    status: ExecutionStatus = "running"
    plans: list[PlanVersion] = Field(default_factory=list)
    records: list[ExecutionStep] = Field(default_factory=list)
    errors: list[ExecutionError] = Field(default_factory=list)
    checkpoint_sequence: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_position(self):
        if self.steps_used > self.config.max_agent_steps:
            raise ValueError("Execution step count exceeds its original budget.")
        if not 0 <= self.next_tool_index <= len(self.pending_calls) <= 8:
            raise ValueError("Execution tool cursor is invalid.")
        if self.phase == "tools" and (
            self.steps_used == 0 or self.context is None or not self.pending_calls
        ):
            raise ValueError("Execution tool checkpoint is incomplete.")
        if self.phase == "completed" and self.result is None:
            raise ValueError("Completed execution has no result.")
        if self.tool_approval is not None and (
            not self.request.allow_tool_approval or self.phase != "tools"
            or self.next_tool_index >= len(self.pending_calls)
            or self.tool_approval.call != self.pending_calls[self.next_tool_index]
        ):
            raise ValueError("Tool approval does not match the pending action.")
        if self.status == "waiting_approval" and (
            self.tool_approval is None or self.tool_approval.decision != "pending"
        ):
            raise ValueError("Waiting execution has no pending approval.")
        if [plan.version for plan in self.plans] != list(range(1, len(self.plans) + 1)):
            raise ValueError("Execution plan versions must be contiguous and ordered.")
        if any(record.plan_version > len(self.plans) for record in self.records):
            raise ValueError("Execution step references an unknown plan version.")
        if len({record.id for record in self.records}) != len(self.records):
            raise ValueError("Execution step IDs must be unique.")
        return self

    @property
    def resumable(self) -> bool:
        # A saved response can finish its pending tools without another model step.
        return (
            self.result is not None
            or (self.phase == "tools" and self.next_tool_index < len(self.pending_calls))
            or (
                self.phase not in {"completed", "exhausted"}
                and self.steps_used < self.config.max_agent_steps
            )
        )

    def summary(self, status: str | None = None) -> dict:
        status = status or self.status
        return {
            "version": self.version,
            "run_id": self.run_id,
            "status": status,
            "phase": self.phase,
            "steps_used": self.steps_used,
            "max_steps": self.config.max_agent_steps,
            "remaining_steps": max(0, self.config.max_agent_steps - self.steps_used),
            "completed_tool_calls": self.tool_call_count,
            "pending_tool_calls": max(0, len(self.pending_calls) - self.next_tool_index),
            "evidence_sources": len(self.evidence),
            "tool_protocol": "json" if self.structured_tools else "native",
            "resume_count": self.resume_count,
            "updated_at": self.updated_at,
            "can_resume": status in {"failed", "interrupted"} and self.resumable,
            "can_approve": status == "waiting_approval",
            "approval": self.tool_approval.model_dump() if self.tool_approval else None,
            "plan_version": self.plans[-1].version if self.plans else None,
            "plan_versions": len(self.plans),
            "step_records": len(self.records),
            "step_states": {
                name: sum(record.status == name for record in self.records)
                for name in ("pending", "running", "completed", "failed", "interrupted", "stopped", "skipped")
            },
            "checkpoint_sequence": self.checkpoint_sequence,
        }


class ExecutionConflict(ValueError):
    pass


class ExecutionStateManager:
    """Manage in-memory lifecycle, plans and step records without persistence."""

    def mark_checkpoint(self, state: ExecutionState):
        if not state.plans:
            self.revise_plan(state, "initial_harness_plan")
        state.updated_at = datetime.now(UTC).isoformat()
        state.checkpoint_sequence += 1

    @staticmethod
    def revise_plan(
        state: ExecutionState, reason: str, *, protocol: Literal["native", "json"] | None = None,
        report_only: bool | None = None,
    ):
        protocol = protocol or ("json" if state.structured_tools else "native")
        previous = state.plans[-1] if state.plans else None
        report_only = (
            previous.report_only if previous is not None else False
        ) if report_only is None else report_only
        if previous is not None and (
            previous.tool_protocol == protocol and previous.report_only == report_only
        ):
            return
        research_tools = ["yahoo_quote"]
        if state.request.include_portfolio:
            research_tools.append("broker_holdings")
        if state.request.consent_search:
            research_tools.append("web_search")
        state.plans.append(PlanVersion(
            version=len(state.plans) + 1, reason=reason,
            created_at=state.created_at if previous is None else datetime.now(UTC).isoformat(),
            tool_protocol=protocol, report_only=report_only,
            stages=[
                PlanStage(id="research", title="Gather authorized evidence", tools=research_tools),
                PlanStage(
                    id="report", title="Validate an evidence-backed report",
                    tools=["submit_report"], depends_on=["research"],
                ),
            ],
        ))

    def start_step(
        self, state: ExecutionState, *, kind: Literal["model", "tool"], name: str, iteration: int,
        logical_key: str, input: dict | None = None,
    ) -> ExecutionStep:
        if not state.plans:
            self.revise_plan(state, "initial_harness_plan")
        previous = [record for record in state.records if record.logical_key == logical_key]
        pending = next((record for record in previous if record.status == "pending"), None)
        if pending is None:
            pending = ExecutionStep(
                logical_key=logical_key, iteration=iteration,
                attempt=len(previous) + 1, plan_version=state.plans[-1].version,
                stage="report" if name == "submit_report" or state.plans[-1].report_only else "research",
                kind=kind, name=name, input=deepcopy(input or {}),
            )
            state.records.append(pending)
        pending.status = "running"
        pending.started_at = datetime.now(UTC).isoformat()
        return pending

    @staticmethod
    def finish_step(
        state: ExecutionState, record: ExecutionStep, *, result: dict | None = None,
        error: ExecutionError | None = None, status: StepStatus | None = None,
    ):
        if record.status not in {"pending", "running"}:
            raise ExecutionConflict("Execution step has already finished.")
        record.status = status or ("failed" if error is not None else "completed")
        record.finished_at = datetime.now(UTC).isoformat()
        record.result = deepcopy(result)
        if error is not None:
            error = error.model_copy(update={"step_id": record.id}, deep=True)
            record.error = error
            state.errors.append(error)

    @staticmethod
    def schedule_tools(state: ExecutionState, calls: list[dict], iteration: int):
        for index, call in enumerate(calls):
            name = call["function"]["name"]
            state.records.append(ExecutionStep(
                logical_key=f"tool:{iteration}:{index}", iteration=iteration, attempt=1,
                plan_version=state.plans[-1].version,
                stage="report" if name == "submit_report" else "research",
                kind="tool", name=name,
                input={"call_id": call["id"], "arguments": call["function"]["arguments"]},
            ))

    def transition(
        self, state: ExecutionState, status: ExecutionStatus,
        error: ExecutionError | None = None,
    ):
        state.status = status
        if error is not None:
            state.errors.append(error)
        step_statuses: dict[ExecutionStatus, StepStatus] = {
            "failed": "failed", "interrupted": "interrupted",
            "stopped": "stopped", "completed": "skipped",
        }
        for record in state.records:
            if record.status == "running" or (
                record.status == "pending" and status in {"stopped", "completed"}
            ):
                step_status = step_statuses.get(status)
                if step_status is not None:
                    self.finish_step(
                        state, record, status=step_status,
                        error=error if record.status == "running" else None,
                    )

    def recover_steps(self, state: ExecutionState):
        for record in state.records:
            if record.status == "running":
                self.finish_step(
                    state, record, status="interrupted",
                    error=ExecutionError(
                        error_type="Interrupted",
                        message="Execution ended before this step result was checkpointed.",
                        retryable=True,
                    ),
                )
