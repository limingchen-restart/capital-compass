import json
import logging
import sqlite3
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import ValidationError

from capital_compass.execution import (
    ExecutionError,
    ExecutionState,
    ExecutionStatus,
    ExecutionStep,
    PlanStage,
    PlanVersion,
    StepStatus,
)
from capital_compass.schemas import ResearchRequest
from capital_compass.secure_storage import StorageProtectionError

if TYPE_CHECKING:
    from capital_compass.history import History

logger = logging.getLogger(__name__)


class ExecutionConflict(ValueError):
    pass


class ExecutionNotFound(ValueError):
    pass


class ExecutionStateManager:
    """Own execution lifecycle, plans, records and atomic SQLite checkpoint recovery."""

    def __init__(self, history: "History | None" = None):
        self.history = history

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

    def checkpoint(
        self, state: ExecutionState, writer: Callable[[ExecutionState], None] | None = None,
    ):
        if not state.plans:
            self.revise_plan(state, "initial_harness_plan")
        state.updated_at = datetime.now(UTC).isoformat()
        state.checkpoint_sequence += 1
        if writer is not None:
            writer(state)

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

    def read_state(self, payload: str, turn_status: str | None = None) -> ExecutionState:
        try:
            state = ExecutionState.model_validate_json(payload)
        except ValidationError as exc:
            raise ValueError(
                "Saved execution checkpoint is invalid or incompatible. Start a new message."
            ) from exc
        if not state.plans:
            self.revise_plan(state, "legacy_checkpoint_adoption")
        if turn_status is not None:
            statuses: dict[str, ExecutionStatus] = {
                "pending": "running", "completed": "completed", "failed": "failed",
                "interrupted": "interrupted", "stopped": "stopped",
            }
            if turn_status not in statuses:
                raise ValueError("Saved execution status is invalid.")
            state.status = statuses[turn_status]
        return state

    def initialize(self, db: sqlite3.Connection):
        db.execute("""CREATE TABLE IF NOT EXISTS executions (
            turn_id INTEGER PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE,
            state_json TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        for row in db.execute(
            "SELECT e.turn_id,e.state_json FROM executions e "
            "JOIN turns t ON t.id=e.turn_id WHERE t.status='pending'"
        ).fetchall():
            try:
                state = self._read_execution(row["state_json"], row["turn_id"])
            except StorageProtectionError:
                raise
            except ValueError:
                logger.error("Cannot recover invalid execution checkpoint turn_id=%s", row["turn_id"])
                db.execute(
                    "UPDATE turns SET status='failed',error=? WHERE id=?",
                    (self._store().encode(
                        "Saved execution checkpoint is invalid or incompatible. Start a new message.",
                        f"turns:{row['turn_id']}:error",
                     ),
                     row["turn_id"]),
                )
                continue
            self.transition(state, "interrupted", ExecutionError(
                error_type="ProcessInterrupted",
                message="Server restarted before execution completed.", retryable=True,
            ))
            self.checkpoint(state)
            self._write(db, row["turn_id"], state)
            db.execute(
                "UPDATE turns SET status='interrupted',error=? WHERE id=?",
                (self._store().encode(
                    "Server restarted. Resume this execution from its last checkpoint.",
                    f"turns:{row['turn_id']}:error",
                 ), row["turn_id"]),
            )
        for row in db.execute("SELECT id FROM turns WHERE status='pending'").fetchall():
            db.execute(
                "UPDATE turns SET status='failed',error=? WHERE id=?",
                (self._store().encode(
                    "Server restarted before this reply completed. Please retry.",
                    f"turns:{row['id']}:error",
                 ), row["id"]),
            )

    def _write(self, db: sqlite3.Connection, turn_id: int, state: ExecutionState):
        state = ExecutionState.model_validate(state.model_dump())
        db.execute(
            "INSERT INTO executions(turn_id,state_json,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(turn_id) DO UPDATE SET "
            "state_json=excluded.state_json,updated_at=excluded.updated_at",
            (turn_id, self._store().encode(
                state.model_dump_json(), f"executions:{turn_id}:state"
             ), state.updated_at),
        )

    def _read_execution(
        self, payload: str, turn_id: int, status: str | None = None,
    ) -> ExecutionState:
        return self.read_state(
            self._store().decode(payload, f"executions:{turn_id}:state"), status
        )

    def _store(self) -> "History":
        if self.history is None:
            raise ExecutionConflict("Execution persistence requires a history store.")
        return self.history

    def save(self, turn_id: int, state: ExecutionState):
        with self._store()._db() as db:
            turn = db.execute(
                "SELECT request_json,status FROM turns WHERE id=?", (turn_id,)
            ).fetchone()
            if turn is None or turn["status"] != "pending":
                raise ExecutionConflict("This execution is no longer active.")
            if ResearchRequest.model_validate_json(self._store().decode(
                turn["request_json"], f"turns:{turn_id}:request"
            )) != state.request:
                raise ExecutionConflict("Execution checkpoint does not match its saved request.")
            previous = db.execute(
                "SELECT state_json FROM executions WHERE turn_id=?", (turn_id,)
            ).fetchone()
            if previous is not None:
                old = self._read_execution(previous["state_json"], turn_id)
                if (
                    old.run_id != state.run_id or old.config != state.config
                    or state.steps_used < old.steps_used
                    or state.checkpoint_sequence <= old.checkpoint_sequence
                    or state.plans[:len(old.plans)] != old.plans
                    or state.errors[:len(old.errors)] != old.errors
                    or len(state.records) < len(old.records)
                ):
                    raise ExecutionConflict("Execution identity, checkpoint or saved history changed.")
                changing = {"status", "result", "error", "finished_at", "started_at"}
                for before, after in zip(old.records, state.records):
                    if (
                        before.model_dump(exclude=changing) != after.model_dump(exclude=changing)
                        or (
                            before.status not in {"pending", "running"} and before != after
                        )
                        or (
                            before.started_at is not None and before.started_at != after.started_at
                        )
                    ):
                        raise ExecutionConflict("Previously recorded execution steps cannot be rewritten.")
            self._write(db, turn_id, state)

    @staticmethod
    def _summary(state: ExecutionState, turn_id: int, context_after_turn: int) -> dict:
        result = state.summary()
        result["context_cleared"] = turn_id <= context_after_turn
        if result["context_cleared"]:
            result["can_resume"] = False
        return result

    def summary_db(
        self, db: sqlite3.Connection, turn_id: int, status: str, context_after_turn: int = 0,
    ):
        row = db.execute("SELECT state_json FROM executions WHERE turn_id=?", (turn_id,)).fetchone()
        return self._summary(
            self._read_execution(row["state_json"], turn_id, status), turn_id, context_after_turn
        ) if row else None

    def _execution_row(self, db: sqlite3.Connection, conversation_id: str, turn_id: int):
        row = db.execute(
            "SELECT t.status,t.request_json,e.state_json,c.context_after_turn FROM turns t "
            "JOIN conversations c ON c.id=t.conversation_id "
            "LEFT JOIN executions e ON e.turn_id=t.id "
            "WHERE t.id=? AND t.conversation_id=?", (turn_id, conversation_id),
        ).fetchone()
        if row is None:
            raise ExecutionNotFound("Execution turn not found in this conversation.")
        if row["state_json"] is None:
            raise ExecutionConflict("This turn has no execution checkpoint.")
        return row

    def execution(self, conversation_id: str, turn_id: int, *, records: bool = False) -> dict:
        with self._store()._db() as db:
            row = self._execution_row(db, conversation_id, turn_id)
            state = self._read_execution(row["state_json"], turn_id, row["status"])
            result = self._summary(state, turn_id, row["context_after_turn"])
            if records:
                result.update(
                    plans=[plan.model_dump() for plan in state.plans],
                    records=[record.model_dump() for record in state.records],
                    errors=[error.model_dump() for error in state.errors],
                    result=state.result,
                )
            return result

    def resume(self, conversation_id: str, turn_id: int) -> ExecutionState:
        with self._store()._db() as db:
            row = self._execution_row(db, conversation_id, turn_id)
            if row["status"] not in {"failed", "interrupted"}:
                raise ExecutionConflict("Only failed or interrupted checkpointed runs can resume.")
            if turn_id <= row["context_after_turn"]:
                raise ExecutionConflict(
                    "This execution predates Clear context and cannot resume. Start a new message."
                )
            state = self._read_execution(row["state_json"], turn_id, row["status"])
            if not state.resumable:
                raise ExecutionConflict("Execution exhausted its original step budget; start a new message.")
            if state.request != ResearchRequest.model_validate_json(self._store().decode(
                row["request_json"], f"turns:{turn_id}:request"
            )):
                raise ExecutionConflict("Execution request does not match its checkpoint.")
            if db.execute(
                "UPDATE turns SET status='pending',error=NULL WHERE id=? AND status=?",
                (turn_id, row["status"]),
            ).rowcount != 1:
                raise ExecutionConflict("Execution state changed. Refresh before resuming.")
            self.recover_steps(state)
            self.transition(state, "running")
            self.checkpoint(state)
            self._write(db, turn_id, state)
            db.execute(
                "UPDATE conversations SET updated_at=? WHERE id=?",
                (state.updated_at, conversation_id),
            )
            return state

    def finish(
        self, turn_id: int, result: dict | None = None, error: str | None = None,
        *, stopped: bool = False,
    ):
        with self._store()._db() as db:
            row = db.execute(
                "SELECT t.status,e.state_json FROM turns t "
                "LEFT JOIN executions e ON e.turn_id=t.id WHERE t.id=?", (turn_id,),
            ).fetchone()
            if row is None:
                raise ExecutionNotFound("Execution turn not found.")
            if row["status"] in {"stopped", "completed"}:
                return
            status: ExecutionStatus = (
                "completed" if result is not None else "stopped" if stopped else "failed"
            )
            if row["state_json"] is not None:
                state = self._read_execution(row["state_json"], turn_id, row["status"])
                state.result = deepcopy(result) if result is not None else state.result
                if result is not None:
                    state.phase = "completed"
                self.transition(
                    state, status, ExecutionError(
                        error_type="Stopped" if stopped else "ExecutionFailed",
                        message=error, retryable=not stopped,
                    ) if error is not None else None,
                )
                self.checkpoint(state)
                self._write(db, turn_id, state)
            db.execute(
                "UPDATE turns SET result_json=?,status=?,error=? WHERE id=?",
                (
                    self._store().encode(json.dumps(result), f"turns:{turn_id}:result")
                    if result is not None else None,
                    status,
                    self._store().encode(error, f"turns:{turn_id}:error")
                    if error is not None else None,
                    turn_id,
                ),
            )

    def stop(self, turn_id: int):
        self.finish(turn_id, error="Stopped by user.", stopped=True)
