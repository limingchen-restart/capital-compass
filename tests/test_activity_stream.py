import json
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event, Thread

import httpx
import pytest
import uvicorn
from test_chat import request, result
from test_execution import action, fake_provider

from capital_compass.api import web
from capital_compass.configuration.config import Settings


@pytest.fixture
def live_app(tmp_path):
    app = web.create_app(Settings(
        _env_file=None, history_db_path=tmp_path / "activity.sqlite3",
    ))
    ready = Event()

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = Server(uvicorn.Config(app, log_level="error", loop="asyncio"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            assert ready.wait(5), "SSE test server did not start."
            with httpx.Client(
                base_url=f"http://127.0.0.1:{listener.getsockname()[1]}", timeout=5,
            ) as client:
                token = client.get("/api/session").json()["token"]
                client.headers["X-Session-Token"] = token
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "SSE test server did not shut down."


def next_activity(lines):
    for line in lines:
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: "))
    pytest.fail("Activity stream ended before an event arrived.")


def test_sse_requires_session_and_replays_current_snapshot(live_app):
    client = live_app
    cid = client.post("/api/conversations", json=request()).json()["id"]
    path = f"/api/conversations/{cid}/activity"
    assert client.get(path, headers={
        "Accept": "text/event-stream", "X-Session-Token": "",
    }).status_code == 403
    assert client.get("/api/conversations/missing/activity", headers={
        "Accept": "text/event-stream",
    }).status_code == 404
    with client.stream("GET", path, headers={"Accept": "text/event-stream"}) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-accel-buffering"] == "no"
        assert next_activity(response.iter_lines()) == {
            "turn_id": None, "status": "idle", "events": [],
        }


@pytest.mark.parametrize("outcome", ["completed", "failed", "stopped"])
def test_sse_pushes_live_changes_and_terminal_status_without_new_requests(
    live_app, monkeypatch, outcome,
):
    client = live_app
    entered, release = Event(), Event()

    class Agent:
        def __init__(self, settings):
            pass

        def run(self, body, history, progress, control, **kwargs):
            progress("model", "Waiting for model.")
            entered.set()
            assert release.wait(5), "Test did not release model."
            control.check()
            if outcome == "failed":
                raise ValueError("Simulated model failure.")
            for index in range(250):
                progress("tool", f"Tool {index}.")
            return result()

    monkeypatch.setattr(web, "Agent", Agent)
    cid = client.post("/api/conversations", json=request()).json()["id"]
    path = f"/api/conversations/{cid}/activity"
    with ExitStack() as stack:
        # Subscribe before the chat starts; both clients receive the existing snapshot.
        first = stack.enter_context(client.stream(
            "GET", path, headers={"Accept": "text/event-stream"},
        ))
        second = stack.enter_context(client.stream(
            "GET", path, headers={"Accept": "text/event-stream"},
        ))
        first_lines, second_lines = first.iter_lines(), second.iter_lines()
        assert next_activity(first_lines)["status"] == "idle"
        assert next_activity(second_lines)["status"] == "idle"
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(client.post, "/api/chat", json=request(conversation_id=cid))
            try:
                assert entered.wait(5)
                for lines in (first_lines, second_lines):
                    while True:
                        live = next_activity(lines)
                        if live["events"][-1]["stage"] == "model":
                            break
                    assert live["status"] == "running"
                    assert not response.done()
                turn_id = live["turn_id"]
                # Disconnecting one viewer must not stop research or other viewers.
                first.close()
                if outcome == "stopped":
                    assert client.post(f"/api/conversations/{cid}/stop", json={
                        "turn_id": turn_id,
                    }).status_code == 200
            finally:
                release.set()
            assert response.result(timeout=5).status_code == (400 if outcome == "failed" else 200)
            while True:
                final = next_activity(second_lines)
                if final["status"] == outcome:
                    break
            assert final["turn_id"] == turn_id
            assert final["events"][-1]["stage"] == outcome
            assert len(final["events"]) <= 200
    # A new connection gets current state, even if it missed all intermediate events.
    with client.stream("GET", path, headers={"Accept": "text/event-stream"}) as reconnected:
        assert next_activity(reconnected.iter_lines())["status"] == outcome
    assert client.get(path).json()["status"] == outcome


def test_sse_continues_across_tool_approval_pause_and_denial(live_app, monkeypatch):
    client = live_app
    fake_provider(monkeypatch, iter([
        action("get_financial_context", {}),
        action("ask_user", {"question": "Please supply missing goals.",
                            "missing_fields": ["goals"]}),
    ]))
    cid = client.post("/api/conversations", json=request()).json()["id"]
    path = f"/api/conversations/{cid}/activity"
    with client.stream("GET", path, headers={"Accept": "text/event-stream"}) as response:
        lines = response.iter_lines()
        assert next_activity(lines)["status"] == "idle"
        paused = client.post("/api/chat", json=request(conversation_id=cid)).json()
        assert paused["status"] == "waiting_approval"
        while next_activity(lines)["status"] != "waiting_approval":
            pass
        denied = client.post(
            f"/api/conversations/{cid}/turns/{paused['turn_id']}/approval",
            json={"approval_id": paused["approval"]["id"], "approved": False},
        )
        assert denied.status_code == 200, denied.text
        assert denied.json()["result"]["clarification"]["missing_fields"] == ["goals"]
        while True:
            final = next_activity(lines)
            if final["status"] == "completed":
                break
        assert final["turn_id"] == paused["turn_id"]
        assert final["events"][-1]["stage"] == "completed"
