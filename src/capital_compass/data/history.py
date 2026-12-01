import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock

from capital_compass.core.schemas import ModelPreference, ResearchRequest
from capital_compass.runtime.checkpoint_store import CheckpointStore
from capital_compass.runtime.execution_state import ExecutionConflict, ExecutionState
from capital_compass.security.secure_storage import HistoryCipher, StorageProtectionError

__all__ = ["ConversationNotFound", "ExecutionConflict", "History"]

class ConversationNotFound(ValueError):
    pass


class History:
    def __init__(self, path: Path, *, recover_pending: bool = True):
        self.path = path
        self.lock = RLock()
        self.initialized = False
        self.recover_pending = recover_pending
        self.cipher: HistoryCipher | None = None
        self.executions = CheckpointStore(self)

    @contextmanager
    def _db(self):
        with self.lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise sqlite3.OperationalError("History directory is unavailable.") from exc
            with closing(sqlite3.connect(self.path, timeout=30)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("PRAGMA secure_delete = ON")
                if not self.initialized:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        self.cipher = HistoryCipher.open(db)
                        db.execute("""CREATE TABLE IF NOT EXISTS conversations (
                            id TEXT PRIMARY KEY, title TEXT NOT NULL,
                            provider TEXT NOT NULL, model TEXT NOT NULL,
                            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                            context_after_turn INTEGER NOT NULL DEFAULT 0)""")
                        db.execute("""CREATE TABLE IF NOT EXISTS turns (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            conversation_id TEXT NOT NULL REFERENCES conversations(id)
                                ON DELETE CASCADE,
                            request_json TEXT NOT NULL, result_json TEXT,
                            status TEXT NOT NULL, error TEXT,
                            created_at TEXT NOT NULL)""")
                        db.execute("""CREATE TABLE IF NOT EXISTS preferences (
                            key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
                        self.executions.initialize(db, recover_pending=self.recover_pending)
                    self.initialized = True
                elif self.cipher is not None:
                    self.cipher.check_database(db)
                with db:
                    yield db

    def encode(self, value: str, scope: str) -> str:
        if self.cipher is None:
            raise StorageProtectionError("Encrypted history is not initialized.")
        return self.cipher.encrypt(value, scope)

    def decode(self, value: str, scope: str) -> str:
        if self.cipher is None:
            raise StorageProtectionError("Encrypted history is not initialized.")
        return self.cipher.decrypt(value, scope)

    def _conversation(self, row) -> dict:
        result = dict(row)
        for field in ("title", "provider", "model"):
            result[field] = self.decode(row[field], f"conversations:{row['id']}:{field}")
        return result

    def create(self, request: ResearchRequest) -> dict:
        now = datetime.now(UTC).isoformat()
        conversation = {
            "id": str(uuid.uuid4()),
            "title": " ".join(request.question.split())[:80],
            "provider": request.provider,
            "model": request.model,
            "created_at": now,
            "updated_at": now,
            "context_after_turn": 0,
        }
        with self._db() as db:
            stored = {
                **conversation,
                **{
                    field: self.encode(conversation[field], f"conversations:{conversation['id']}:{field}")
                    for field in ("title", "provider", "model")
                },
            }
            db.execute(
                "INSERT INTO conversations VALUES "
                "(:id,:title,:provider,:model,:created_at,:updated_at,:context_after_turn)",
                stored,
            )
        return conversation

    def list(self) -> list[dict]:
        with self._db() as db:
            return [
                self._conversation(row)
                for row in db.execute(
                    "SELECT * FROM conversations ORDER BY updated_at DESC, rowid DESC"
                )
            ]

    def get(self, conversation_id: str) -> dict:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if row is None:
                raise ConversationNotFound("Conversation not found.")
            result = self._conversation(row)
            result["turns"] = []
            for turn in db.execute(
                "SELECT * FROM turns WHERE conversation_id=? ORDER BY id", (conversation_id,)
            ):
                result["turns"].append(
                    {
                        "id": turn["id"],
                        "status": turn["status"],
                        "error": self.decode(turn["error"], f"turns:{turn['id']}:error")
                        if turn["error"] is not None else None,
                        "created_at": turn["created_at"],
                        "request": json.loads(self.decode(
                            turn["request_json"], f"turns:{turn['id']}:request"
                        )),
                        "result": json.loads(self.decode(
                            turn["result_json"], f"turns:{turn['id']}:result"
                        )) if turn["result_json"] is not None else None,
                        "execution": self.executions.summary_db(
                            db, turn["id"], turn["status"], row["context_after_turn"]
                        ),
                    }
                )
            return result

    def save_execution(self, turn_id: int, state: ExecutionState):
        self.executions.save(turn_id, state)

    def execution(self, conversation_id: str, turn_id: int) -> dict:
        return self.executions.execution(conversation_id, turn_id)

    def resume_execution(self, conversation_id: str, turn_id: int) -> ExecutionState:
        return self.executions.resume(conversation_id, turn_id)

    def stop_execution(self, turn_id: int):
        self.executions.stop(turn_id)

    def append(self, conversation_id: str, request: ResearchRequest) -> int:
        now = datetime.now(UTC).isoformat()
        with self._db() as db:
            if db.execute(
                "SELECT 1 FROM turns t JOIN conversations c ON c.id=t.conversation_id "
                "WHERE t.conversation_id=? AND t.status='waiting_approval' "
                "AND t.id>c.context_after_turn", (conversation_id,),
            ).fetchone():
                raise ExecutionConflict("Approve, deny or stop the pending tool before sending a message.")
            cursor = db.execute(
                "INSERT INTO turns(conversation_id,request_json,status,created_at) VALUES(?,?,'pending',?)",
                (conversation_id, "", now),
            )
            db.execute(
                "UPDATE conversations SET model=?,updated_at=? WHERE id=?",
                (self.encode(request.model, f"conversations:{conversation_id}:model"),
                 now, conversation_id),
            )
            if cursor.lastrowid is None:
                raise sqlite3.DatabaseError("Could not identify the saved message.")
            db.execute(
                "UPDATE turns SET request_json=? WHERE id=?",
                (self.encode(request.model_dump_json(), f"turns:{cursor.lastrowid}:request"),
                 cursor.lastrowid),
            )
            return cursor.lastrowid

    def finish(
        self,
        turn_id: int,
        result: dict | None = None,
        error: str | None = None,
        *,
        stopped: bool = False,
    ):
        self.executions.finish(turn_id, result=result, error=error, stopped=stopped)

    def delete(self, conversation_id: str):
        with self._db() as db:
            if db.execute("DELETE FROM conversations WHERE id=?", (conversation_id,)).rowcount == 0:
                raise ConversationNotFound("Conversation not found.")

    def clear_context(self, conversation_id: str):
        with self._db() as db:
            if db.execute(
                "UPDATE conversations SET context_after_turn=("
                "SELECT COALESCE(MAX(id),0) FROM turns WHERE conversation_id=?),updated_at=? "
                "WHERE id=?",
                (conversation_id, datetime.now(UTC).isoformat(), conversation_id),
            ).rowcount == 0:
                raise ConversationNotFound("Conversation not found.")

    def model_preference(self) -> ModelPreference:
        with self._db() as db:
            row = db.execute("SELECT value FROM preferences WHERE key='model'").fetchone()
            if row:
                return ModelPreference.model_validate_json(
                    self.decode(row["value"], "preferences:model")
                )
            last = db.execute(
                "SELECT * FROM conversations ORDER BY updated_at DESC,rowid DESC LIMIT 1"
            ).fetchone()
            return ModelPreference(
                provider=self.decode(last["provider"], f"conversations:{last['id']}:provider"),
                model=self.decode(last["model"], f"conversations:{last['id']}:model"),
            ) if last else ModelPreference()

    def save_model_preference(self, preference: ModelPreference):
        with self._db() as db:
            db.execute(
                "INSERT INTO preferences(key,value) VALUES('model',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.encode(preference.model_dump_json(), "preferences:model"),),
            )
