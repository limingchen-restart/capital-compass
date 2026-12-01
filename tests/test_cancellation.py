import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from capital_compass.api import web
from capital_compass.configuration.config import Settings
from capital_compass.data.history import History
from capital_compass.integrations import providers
from capital_compass.runtime import agent_orchestrator as agent
from capital_compass.runtime import planner, tool_executor
from capital_compass.runtime.cancellation import RunControl, RunStopped


@pytest.mark.parametrize("preflight", [False, True])
@pytest.mark.parametrize("structured", [False, True])
def test_stop_interrupts_pending_model_http_and_closes_transport(
    monkeypatch, preflight, structured
):
    entered, interrupted, closed = Event(), Event(), Event()

    class BlockingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                interrupted.set()

        async def aclose(self):
            closed.set()

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        providers.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=BlockingTransport(), **kwargs),
    )
    provider = providers.Provider(Settings(model_timeout_seconds=600), "ollama")
    control = RunControl()
    options = {"control": control}
    if structured and not preflight:
        options["structured_tools"] = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            provider.validate_model if preflight else provider.complete,
            "test",
            *([] if preflight else [[{"role": "system", "content": "Safety"}], []]),
            **options,
        )
        try:
            assert entered.wait(5)
        finally:
            started = time.monotonic()
            control.stop()
        with pytest.raises(RunStopped):
            future.result(timeout=2)
        assert time.monotonic() - started < 2
    assert interrupted.is_set()
    assert closed.is_set()


def test_stopping_during_read_only_tool_prevents_all_further_agent_steps(monkeypatch):
    entered, release, finished = Event(), Event(), Event()
    calls = []

    class Provider:
        def __init__(self, *args):
            pass

        def validate_model(self, model, control, *, structured_tools=False):
            control.check()

        def complete(self, model, messages, tools, control, *, structured_tools=False):
            calls.append("model")
            return {
                "tool_calls": [
                    {
                        "id": "quote",
                        "function": {
                            "name": "yahoo_quote",
                            "arguments": '{"symbol":"VTI"}',
                        },
                    }
                ]
            }

    def quote(symbol):
        entered.set()
        assert release.wait(5)
        finished.set()
        return {"symbol": symbol, "close": 100}

    monkeypatch.setattr(planner, "Provider", Provider)
    monkeypatch.setattr(tool_executor.tools, "quote", quote)
    control = RunControl()
    from capital_compass.core.schemas import ResearchRequest

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            agent.AgentOrchestrator(Settings()).run,
            ResearchRequest(model="test", question="Compare funds"),
            control=control,
        )
        try:
            assert entered.wait(5)
            control.stop()
            with pytest.raises(RunStopped):
                future.result(timeout=2)
        finally:
            release.set()
    assert finished.wait(2)
    assert calls == ["model"]


def test_control_preserves_operation_errors_and_does_not_start_after_stop():
    control = RunControl()

    def fail():
        raise ValueError("Explicit tool failure")

    with pytest.raises(ValueError, match="Explicit tool failure"):
        control.call(fail)
    control.stop()
    with pytest.raises(RunStopped):
        control.call(lambda: pytest.fail("A stopped run started another tool"))


def test_stop_api_is_turn_scoped_persistent_and_releases_research_lock(monkeypatch, tmp_path):
    entered, release = Event(), Event()

    class Agent:
        def __init__(self, settings):
            pass

        def run(self, body, history, progress, control, **kwargs):
            if body.question == "block":
                progress("model", "Waiting for model.")
                entered.set()
                control.call(lambda: release.wait(10))
            return {
                "report": {"summary": "Done", "suggestions": [], "limitations": ["Test only"]},
                "evidence": {},
            }

    monkeypatch.setattr(web, "Agent", Agent)
    path = tmp_path / "history.sqlite3"
    with TestClient(
        web.create_app(Settings(history_db_path=path)), base_url="http://localhost"
    ) as client:
        headers = {"X-Session-Token": client.get("/api/session").json()["token"]}
        body = {"model": "test", "question": "block"}
        chat = client.post("/api/conversations", headers=headers, json=body).json()
        other = client.post("/api/conversations", headers=headers, json=body).json()
        stop_path = f"/api/conversations/{chat['id']}/stop"
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                client.post,
                "/api/chat",
                headers=headers,
                json={**body, "conversation_id": chat["id"]},
            )
            try:
                assert entered.wait(5)
                activity = client.get(
                    f"/api/conversations/{chat['id']}/activity", headers=headers
                ).json()
                stop_body = {"turn_id": activity["turn_id"]}
                assert client.post(stop_path, json=stop_body).status_code == 403
                assert (
                    client.post(
                        stop_path, headers=headers, json={"turn_id": stop_body["turn_id"] + 1}
                    ).status_code
                    == 409
                )
                assert (
                    client.post(
                        f"/api/conversations/{other['id']}/stop", headers=headers, json=stop_body
                    ).status_code
                    == 409
                )
                started = time.monotonic()
                assert client.post(stop_path, headers=headers, json=stop_body).status_code == 200
                response = future.result(timeout=2)
                assert time.monotonic() - started < 2
                assert response.json()["status"] == "stopped"
                assert (
                    client.post(stop_path, headers=headers, json=stop_body).json()["status"]
                    == "stopped"
                )
                turn = client.get(f"/api/conversations/{chat['id']}", headers=headers).json()[
                    "turns"
                ][0]
                assert turn["status"] == "stopped"
                assert turn["error"] == "Stopped by user."
                assert turn["result"] is None
                response = client.post(
                    "/api/chat",
                    headers=headers,
                    json={
                        **body,
                        "question": "continue",
                        "conversation_id": chat["id"],
                    },
                )
                assert response.status_code == 200
                assert client.post(stop_path, headers=headers, json=stop_body).status_code == 409
            finally:
                release.set()
    assert History(path).get(chat["id"])["turns"][0]["status"] == "stopped"
