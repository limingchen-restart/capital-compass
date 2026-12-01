import asyncio
import json
import logging
import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock, RLock

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from yfinance.exceptions import YFException

from capital_compass.api.finance_api import register_finance
from capital_compass.configuration.config import Settings
from capital_compass.configuration.settings_store import SettingsStore
from capital_compass.core.errors import upstream_message
from capital_compass.core.schemas import (
    ApprovalDecision,
    AppSettingsUpdate,
    ChatRequest,
    ExchangeRequest,
    ModelMetadata,
    ModelPreference,
    ResearchRequest,
    StopRequest,
)
from capital_compass.data.finance import FinanceStore
from capital_compass.data.history import ConversationNotFound, ExecutionConflict, History
from capital_compass.integrations.brokers import Broker
from capital_compass.integrations.providers import Provider, require_local_provider
from capital_compass.runtime.agent_orchestrator import AgentOrchestrator as Agent
from capital_compass.runtime.cancellation import RunControl, RunStopped
from capital_compass.runtime.checkpoint_store import ExecutionNotFound
from capital_compass.runtime.execution_state import ExecutionState
from capital_compass.services.monitoring import Monitor

STATIC = Path(__file__).parents[1] / "static"
logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None, *, load_saved_settings: bool | None = None
) -> FastAPI:
    load_saved = settings is None if load_saved_settings is None else load_saved_settings
    settings = settings or Settings()
    history = History(settings.history_db_path)
    finance_store = FinanceStore(history)
    monitor = Monitor(finance_store)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        monitor.start()
        try:
            yield
        finally:
            monitor.stop()

    app = FastAPI(title="CapitalCompass", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    token = secrets.token_urlsafe(32)
    research_lock = Lock()
    activity_lock = RLock()
    activity_listeners: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
    activity = {
        "conversation_id": None,
        "turn_id": None,
        "status": "idle",
        "sequence": 0,
        "events": [],
        "control": None,
    }

    def publish_activity(stage: str, message: str):
        with activity_lock:
            activity["sequence"] += 1
            activity["events"].append(
                {
                    "id": activity["sequence"],
                    "stage": stage,
                    "message": message,
                    "created_at": datetime.now(UTC).isoformat(),
                }
            )
            activity["events"] = activity["events"][-200:]
            if stage in ("completed", "failed", "stopping", "stopped", "waiting_approval"):
                activity["status"] = stage
            for loop, changed in activity_listeners:
                loop.call_soon_threadsafe(changed.set)

    executions = history.executions
    configuration = SettingsStore(settings, history, load_saved=load_saved)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.middleware("http")
    async def local_boundary(request: Request, call_next):
        if request.client and request.client.host not in ("127.0.0.1", "::1", "testclient"):
            return JSONResponse({"detail": "Loopback access only."}, status_code=403)
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.headers.get('host')}":
            return JSONResponse({"detail": "Cross-origin access denied."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    def authorize(x_session_token: str = Header(default="")):
        if not secrets.compare_digest(x_session_token, token):
            raise HTTPException(
                403,
                "Local session expired or invalid. Refresh this page after restarting the server.",
            )

    register_finance(app, finance_store, monitor, authorize, configuration, research_lock)

    @app.exception_handler(YFException)
    @app.exception_handler(TimeoutError)
    async def market_error(request: Request, exc: YFException):
        logger.warning("request=%s error_type=%s", request.url.path, type(exc).__name__)
        return JSONResponse({"detail": "Market data is unavailable. Retry later."}, status_code=502)

    @app.exception_handler(ValueError)
    async def value_error(request: Request, exc: ValueError):
        logger.warning("request=%s error_type=ValueError", request.url.path)
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        return JSONResponse(
            {
                "detail": [
                    {key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()
                ]
            },
            status_code=422,
        )

    @app.exception_handler(httpx.HTTPError)
    async def upstream_error(request: Request, exc: httpx.HTTPError):
        logger.warning("request=%s error_type=%s", request.url.path, type(exc).__name__)
        return JSONResponse(
            {"detail": upstream_message(exc, configuration.snapshot())},
            status_code=502,
        )

    @app.exception_handler(ExecutionNotFound)
    @app.exception_handler(ConversationNotFound)
    async def not_found(request: Request, exc: ConversationNotFound):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(ExecutionConflict)
    async def execution_conflict(request: Request, exc: ExecutionConflict):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(sqlite3.Error)
    async def history_error(request: Request, exc: sqlite3.Error):
        logger.error("request=%s history_error_type=%s", request.url.path, type(exc).__name__)
        return JSONResponse(
            {
                "detail": "Chat history storage failed. Check disk space and history database access."
            },
            status_code=500,
        )

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/notices/{notice}")
    def public_notice(notice: str):
        files = {
            "financial-risk": "FINANCIAL_RISK_NOTICE.md",
            "privacy": "PRIVACY_NOTICE.md",
        }
        if notice not in files:
            raise HTTPException(404, "Notice not found.")
        return FileResponse(STATIC / files[notice], media_type="text/plain; charset=utf-8")

    @app.get("/api/session")
    def session():
        return {"token": token, "plaid_environment": configuration.snapshot().plaid_env}

    @app.get("/api/settings", dependencies=[Depends(authorize)])
    def get_settings():
        return configuration.view()

    @app.put("/api/settings", dependencies=[Depends(authorize)])
    def save_settings(body: AppSettingsUpdate):
        if not research_lock.acquire(blocking=False):
            raise HTTPException(409, "Wait for the active reply before saving settings.")
        try:
            return configuration.save(body)
        finally:
            research_lock.release()

    @app.post("/api/settings/models", dependencies=[Depends(authorize)])
    def preview_models(body: AppSettingsUpdate):
        require_local_provider(body.provider)
        return discover_models(configuration.preview(body), body.provider)

    def discover_models(settings: Settings, kind: str) -> dict:
        provider = Provider(settings, kind)
        names = provider.models()

        def describe(name: str) -> tuple[str, ModelMetadata | None, str | None]:
            try:
                return name, provider.describe_model(name), None
            except (ValueError, httpx.HTTPError) as exc:
                logger.warning(
                    "Model capability discovery failed error_type=%s", type(exc).__name__
                )
                detail = (
                    "Could not read model capabilities. " + upstream_message(exc, settings)
                    if isinstance(exc, httpx.HTTPError)
                    else "Could not read model capabilities. Check Ollama and reload models."
                )
                return name, None, detail

        metadata = {}
        errors = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            for name, info, error in pool.map(describe, names):
                if info is not None:
                    metadata[name] = info.model_dump(mode="json")
                if error is not None:
                    errors[name] = error
        return {"models": names, "model_metadata": metadata, "metadata_errors": errors}

    @app.get("/api/models", dependencies=[Depends(authorize)])
    def models(provider: str = "ollama"):
        require_local_provider(provider)
        return discover_models(configuration.snapshot(), provider)

    @app.get("/api/preferences/model", dependencies=[Depends(authorize)])
    def model_preference():
        return history.model_preference().model_dump(mode="json")

    @app.put("/api/preferences/model", dependencies=[Depends(authorize)])
    def save_model_preference(body: ModelPreference):
        require_local_provider(body.provider)
        if body.metadata is not None and (
            body.metadata.base_url.rstrip("/")
            != configuration.snapshot().ollama_base_url.rstrip("/")
        ):
            raise ValueError("Model metadata belongs to a different endpoint. Reload models.")
        history.save_model_preference(body)
        return body.model_dump(mode="json")

    @app.post("/api/research", dependencies=[Depends(authorize)])
    def research(body: ResearchRequest):
        require_local_provider(body.provider)
        if body.allow_tool_approval:
            raise ValueError("Dynamic approvals require a persisted /api/chat conversation.")
        if not research_lock.acquire(blocking=False):
            raise HTTPException(409, "Research already running. Wait for it to finish.")
        try:
            return Agent(configuration.snapshot()).run(body)
        finally:
            research_lock.release()

    @app.get("/api/conversations", dependencies=[Depends(authorize)])
    def conversations():
        return {"conversations": history.list()}

    @app.post("/api/conversations", dependencies=[Depends(authorize)])
    def create_conversation(body: ResearchRequest):
        require_local_provider(body.provider)
        return history.create(body)

    @app.get("/api/conversations/{conversation_id}", dependencies=[Depends(authorize)])
    def conversation(conversation_id: str):
        return history.get(conversation_id)

    @app.get("/api/conversations/{conversation_id}/activity", dependencies=[Depends(authorize)])
    def conversation_activity(conversation_id: str, request: Request):
        history.get(conversation_id)

        def snapshot():
            if activity["conversation_id"] != conversation_id:
                return {"turn_id": None, "status": "idle", "events": []}
            return {
                "turn_id": activity["turn_id"],
                "status": activity["status"],
                "events": list(activity["events"]),
            }

        if "text/event-stream" not in request.headers.get("accept", ""):
            with activity_lock:
                return snapshot()

        async def events():
            changed = asyncio.Event()
            listener = (asyncio.get_running_loop(), changed)
            with activity_lock:
                activity_listeners.add(listener)
            try:
                while True:
                    with activity_lock:
                        changed.clear()
                        data = snapshot()
                    yield f"event: activity\ndata: {json.dumps(data)}\n\n"
                    while True:
                        try:
                            await asyncio.wait_for(changed.wait(), timeout=15)
                            break
                        except TimeoutError:
                            yield ": heartbeat\n\n"
            finally:
                with activity_lock:
                    activity_listeners.remove(listener)

        return StreamingResponse(
            events(), media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.delete("/api/conversations/{conversation_id}", dependencies=[Depends(authorize)])
    def delete_conversation(conversation_id: str):
        if not research_lock.acquire(blocking=False):
            raise HTTPException(409, "Wait for the active reply before deleting a conversation.")
        try:
            history.delete(conversation_id)
            return {"deleted": True}
        finally:
            research_lock.release()

    @app.post(
        "/api/conversations/{conversation_id}/context/clear", dependencies=[Depends(authorize)],
    )
    def clear_conversation_context(conversation_id: str):
        if not research_lock.acquire(blocking=False):
            raise HTTPException(409, "Wait for the active reply before clearing context.")
        try:
            history.clear_context(conversation_id)
            return history.get(conversation_id)
        finally:
            research_lock.release()

    @app.post("/api/conversations/{conversation_id}/stop", dependencies=[Depends(authorize)])
    def stop_conversation(conversation_id: str, body: StopRequest):
        conversation = history.get(conversation_id)
        waiting = any(
            turn["id"] == body.turn_id and turn["status"] == "waiting_approval"
            for turn in conversation["turns"]
        )
        if waiting:
            if not research_lock.acquire(blocking=False):
                raise HTTPException(409, "Research already running. Wait for it to finish.")
            try:
                if executions.execution(conversation_id, body.turn_id)["status"] != "waiting_approval":
                    raise HTTPException(409, "This turn is no longer waiting. Refresh its activity.")
                executions.stop(body.turn_id)
                with activity_lock:
                    if (
                        activity["conversation_id"] == conversation_id
                        and activity["turn_id"] == body.turn_id
                    ):
                        publish_activity("stopped", "Research stopped by user.")
                return {"status": "stopped", "turn_id": body.turn_id}
            finally:
                research_lock.release()
        with activity_lock:
            if (
                activity["conversation_id"] != conversation_id
                or activity["turn_id"] != body.turn_id
                or activity["status"] not in ("running", "stopping", "stopped")
            ):
                raise HTTPException(409, "This turn is not running. Refresh its activity.")
            if activity["status"] == "running":
                executions.stop(body.turn_id)
                activity["control"].stop()
                publish_activity("stopping", "Stop requested; cancelling the active research.")
            return {"status": activity["status"], "turn_id": body.turn_id}

    @app.get(
        "/api/conversations/{conversation_id}/turns/{turn_id}/execution",
        dependencies=[Depends(authorize)],
    )
    def execution_status(conversation_id: str, turn_id: int):
        return executions.execution(conversation_id, turn_id)

    @app.get(
        "/api/conversations/{conversation_id}/turns/{turn_id}/execution/records",
        dependencies=[Depends(authorize)],
    )
    def execution_records(conversation_id: str, turn_id: int):
        return executions.execution(conversation_id, turn_id, records=True)

    @app.post(
        "/api/conversations/{conversation_id}/turns/{turn_id}/resume",
        dependencies=[Depends(authorize)],
    )
    def resume_execution(conversation_id: str, turn_id: int):
        if not research_lock.acquire(blocking=False):
            raise HTTPException(409, "Research already running. Wait for it to finish.")
        try:
            conversation = history.get(conversation_id)
            require_local_provider(conversation["provider"])
            state = executions.resume(conversation_id, turn_id)
            prior = [
                turn for turn in conversation["turns"]
                if turn["status"] == "completed" and turn["id"] < turn_id
                and turn["id"] > conversation["context_after_turn"]
            ]
            return execute_turn(
                configuration.snapshot(), state.request, prior, conversation_id, turn_id, state
            )
        finally:
            finish_activity(conversation_id)
            research_lock.release()

    def finish_activity(conversation_id: str):
        with activity_lock:
            unfinished = activity["conversation_id"] == conversation_id and activity[
                "status"
            ] in ("running", "stopping")
            if unfinished:
                publish_activity("failed", "Research failed. See the reply error for details.")

    @app.post(
        "/api/conversations/{conversation_id}/turns/{turn_id}/approval",
        dependencies=[Depends(authorize)],
    )
    def decide_approval(conversation_id: str, turn_id: int, body: ApprovalDecision):
        if not research_lock.acquire(blocking=False):
            raise HTTPException(409, "Research already running. Wait for it to finish.")
        try:
            conversation = history.get(conversation_id)
            require_local_provider(conversation["provider"])
            state = executions.decide_approval(
                conversation_id, turn_id, body.approval_id, body.approved,
            )
            prior = [
                turn for turn in conversation["turns"]
                if turn["status"] == "completed" and turn["id"] < turn_id
                and turn["id"] > conversation["context_after_turn"]
            ]
            return execute_turn(
                configuration.snapshot(), state.request, prior, conversation_id, turn_id, state,
            )
        finally:
            finish_activity(conversation_id)
            research_lock.release()

    def execute_turn(
        snapshot: Settings, request: ResearchRequest, prior: list[dict],
        conversation_id: str, turn_id: int, resume: ExecutionState | None = None,
    ):
        control = RunControl()
        with activity_lock:
            activity.update(
                conversation_id=conversation_id,
                turn_id=turn_id,
                status="running",
                sequence=0,
                events=[],
                control=control,
            )
        result = None
        failure_recorded = False

        def checkpoint(state: ExecutionState):
            with activity_lock:
                control.check()
                executions.save(turn_id, state)

        try:
            publish_activity(
                "resuming" if resume is not None else "preparing",
                "Resuming saved execution; original evidence timestamps and step budget apply."
                if resume is not None else "Preparing the research context.",
            )
            result = Agent(snapshot).run(
                request, history=prior, progress=publish_activity, control=control,
                checkpoint=checkpoint, resume=resume,
                checkpoint_store=executions,
            )
            with activity_lock:
                control.check()
                if result.get("status") == "waiting_approval":
                    publish_activity("waiting_approval", "Approve or deny the requested tool in chat.")
                    return {
                        "conversation_id": conversation_id, "turn_id": turn_id,
                        "status": "waiting_approval", "approval": result["approval"], "result": None,
                    }
                executions.finish(turn_id, result=result)
                publish_activity("completed", "Research report saved.")
        except RunStopped:
            failure_recorded = True
            executions.finish(turn_id, error="Stopped by user.", stopped=True)
            publish_activity("stopped", "Research stopped by user.")
            return {
                "conversation_id": conversation_id, "turn_id": turn_id,
                "status": "stopped", "result": None,
            }
        except (ValueError, httpx.HTTPError, TimeoutError) as exc:
            if control.cancelled.is_set():
                failure_recorded = True
                executions.finish(turn_id, error="Stopped by user.", stopped=True)
                publish_activity("stopped", "Research stopped by user.")
                return {
                    "conversation_id": conversation_id, "turn_id": turn_id,
                    "status": "stopped", "result": None,
                }
            detail = (
                upstream_message(exc, snapshot) if isinstance(exc, httpx.HTTPError) else str(exc)
            )
            failure_recorded = True
            executions.finish(turn_id, error=detail)
            raise
        finally:
            if result is None and not failure_recorded:
                logger.error("Unexpected chat reply failure turn_id=%s", turn_id)
                executions.finish(
                    turn_id, error="Reply failed unexpectedly. Please retry; check server logs."
                )
        return {"conversation_id": conversation_id, "turn_id": turn_id, "result": result}

    @app.post("/api/chat", dependencies=[Depends(authorize)])
    def chat(body: ChatRequest):
        require_local_provider(body.provider)
        if not research_lock.acquire(blocking=False):
            raise HTTPException(409, "Research already running. Wait for it to finish.")
        try:
            snapshot = configuration.snapshot()
            conversation = history.get(body.conversation_id)
            if body.provider != conversation["provider"]:
                raise HTTPException(
                    409,
                    "Start a new chat to change provider. Saved context stays "
                    "with the provider selected for this conversation.",
                )
            if body.provider == "remote" and not body.consent_remote:
                raise ValueError(
                    "Explicit consent is required to send conversation context remotely."
                )
            request = ResearchRequest.model_validate(body.model_dump(exclude={"conversation_id"}))
            prior = [
                turn for turn in conversation["turns"]
                if turn["status"] == "completed"
                and turn["id"] > conversation["context_after_turn"]
            ]
            turn_id = history.append(body.conversation_id, request)
            return execute_turn(snapshot, request, prior, body.conversation_id, turn_id)
        finally:
            finish_activity(body.conversation_id)
            research_lock.release()

    @app.post("/api/broker/link", dependencies=[Depends(authorize)])
    def link():
        return {"link_token": Broker(configuration.snapshot()).link_token()}

    @app.post("/api/broker/exchange", dependencies=[Depends(authorize)])
    def exchange(body: ExchangeRequest):
        return {
            "connected_items": Broker(configuration.snapshot()).exchange(
                body.public_token, body.institution_name, body.institution_id
            )
        }

    @app.get("/api/broker/connections", dependencies=[Depends(authorize)])
    def broker_connections():
        return {"connections": Broker(configuration.snapshot()).connections()}

    @app.post("/api/broker/connections/refresh", dependencies=[Depends(authorize)])
    def refresh_broker_connections():
        return {"connections": Broker(configuration.snapshot()).refresh_connections()}

    @app.get("/api/broker/holdings", dependencies=[Depends(authorize)])
    def holdings():
        return Broker(configuration.snapshot()).holdings()

    @app.delete("/api/broker", dependencies=[Depends(authorize)])
    def disconnect():
        Broker(configuration.snapshot()).disconnect()
        return {"disconnected": True}

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
