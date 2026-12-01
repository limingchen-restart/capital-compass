"""Encrypted checkpoint persistence, validation and recovery."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from copy import deepcopy
from typing import TYPE_CHECKING

from pydantic import ValidationError

from capital_compass.core.schemas import ResearchRequest
from capital_compass.runtime.execution_state import (
    ExecutionConflict,
    ExecutionError,
    ExecutionState,
    ExecutionStateManager,
    ExecutionStatus,
)
from capital_compass.security.secure_storage import StorageProtectionError

if TYPE_CHECKING:
    from capital_compass.data.history import History

logger = logging.getLogger(__name__)


class ExecutionNotFound(ValueError):
    pass


class CheckpointStore:
    def __init__(self, history: History | None = None):
        self.history = history
        self.state_manager = ExecutionStateManager()

    def checkpoint(
        self, state: ExecutionState, writer: Callable[[ExecutionState], None] | None = None,
    ):
        self.state_manager.mark_checkpoint(state)
        if writer is not None:
            writer(state)

    def read_state(self, payload: str, turn_status: str | None = None) -> ExecutionState:
        try:
            state = ExecutionState.model_validate_json(payload)
        except ValidationError as exc:
            raise ValueError(
                "Saved execution checkpoint is invalid or incompatible. Start a new message."
            ) from exc
        if not state.plans:
            self.state_manager.revise_plan(state, "legacy_checkpoint_adoption")
        if turn_status is not None:
            statuses: dict[str, ExecutionStatus] = {
                "pending": "running", "completed": "completed", "failed": "failed",
                "interrupted": "interrupted", "stopped": "stopped",
                "waiting_approval": "waiting_approval",
            }
            if turn_status not in statuses:
                raise ValueError("Saved execution status is invalid.")
            state.status = statuses[turn_status]
        return state

    def initialize(self, db: sqlite3.Connection, *, recover_pending: bool = True):
        db.execute("""CREATE TABLE IF NOT EXISTS executions (
            turn_id INTEGER PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE,
            state_json TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        if not recover_pending:
            return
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
            self.state_manager.transition(state, "interrupted", ExecutionError(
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

    def _store(self) -> History:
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
            if state.status == "waiting_approval":
                db.execute("UPDATE turns SET status='waiting_approval' WHERE id=?", (turn_id,))

    @staticmethod
    def _summary(state: ExecutionState, turn_id: int, context_after_turn: int) -> dict:
        result = state.summary()
        result["context_cleared"] = turn_id <= context_after_turn
        if result["context_cleared"]:
            result["can_resume"] = False
            result["can_approve"] = False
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
            self.state_manager.recover_steps(state)
            self.state_manager.transition(state, "running")
            self.checkpoint(state)
            self._write(db, turn_id, state)
            db.execute(
                "UPDATE conversations SET updated_at=? WHERE id=?",
                (state.updated_at, conversation_id),
            )
            return state

    def decide_approval(
        self, conversation_id: str, turn_id: int, approval_id: str, approved: bool,
    ) -> ExecutionState:
        with self._store()._db() as db:
            row = self._execution_row(db, conversation_id, turn_id)
            if row["status"] != "waiting_approval" or turn_id <= row["context_after_turn"]:
                raise ExecutionConflict("This approval is no longer pending. Refresh the chat.")
            state = self._read_execution(row["state_json"], turn_id, row["status"])
            approval = state.tool_approval
            if approval is None or approval.id != approval_id or approval.decision != "pending":
                raise ExecutionConflict("Approval changed. Refresh before deciding.")
            if state.request != ResearchRequest.model_validate_json(self._store().decode(
                row["request_json"], f"turns:{turn_id}:request",
            )):
                raise ExecutionConflict("Execution request does not match its checkpoint.")
            approval.decision = "approved" if approved else "denied"
            self.state_manager.transition(state, "running")
            self.checkpoint(state)
            self._write(db, turn_id, state)
            db.execute("UPDATE turns SET status='pending',error=NULL WHERE id=?", (turn_id,))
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
                state.tool_approval = None
                self.state_manager.transition(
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
