import httpx
import pytest

from capital_compass.configuration.config import Settings
from capital_compass.core.errors import upstream_message


@pytest.mark.parametrize("exception", [httpx.ReadTimeout, httpx.ConnectTimeout])
def test_timeout_is_actionable_without_sensitive_payload(exception):
    request = httpx.Request(
        "POST", "http://localhost:11434/v1/chat/completions", content="private-question"
    )
    error = exception("private upstream message", request=request)
    detail = upstream_message(error, Settings())
    assert "Ollama" in detail
    assert "MODEL_TIMEOUT_SECONDS" in detail
    assert "private" not in detail


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_http_status_is_visible_but_body_is_not(status):
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(status, request=request, text="private-upstream-body")
    error = httpx.HTTPStatusError("private message", request=request, response=response)
    detail = upstream_message(error, Settings())
    assert str(status) in detail
    assert "private" not in detail


def test_ollama_connection_failure():
    error = httpx.ConnectError(
        "connection refused", request=httpx.Request("GET", "http://localhost:11434/v1/models")
    )
    assert "Start Ollama" in upstream_message(error, Settings())


@pytest.mark.parametrize(
    "body, expected",
    [
        ("context length exceeded: private-question", "Try Compact context"),
        ("failed to parse tool call: private-question", "tool-call parsing"),
    ],
)
def test_ollama_400_diagnosis_is_actionable_without_echoing_body(body, expected):
    request = httpx.Request("POST", "http://localhost:11434/api/chat")
    response = httpx.Response(400, request=request, json={"error": body})
    error = httpx.HTTPStatusError("private message", request=request, response=response)
    detail = upstream_message(error, Settings(_env_file=None))
    assert expected in detail
    assert "private" not in detail


def test_dns_error_detected_through_wrapped_context_without_host_leak():
    dns_error = socket.gaierror(socket.EAI_NONAME, "private-host-name")
    transport_error = RuntimeError("private transport error")
    transport_error.__context__ = dns_error
    error = httpx.ConnectError(
        "private connect error",
        request=httpx.Request("GET", "https://example.com/openai/v1/models"),
    )
    error.__cause__ = transport_error
    detail = upstream_message(error, Settings())
    assert "hostname (DNS)" in detail
    assert "Consume / View code" in detail
    assert "VPN" in detail
    assert "private-host-name" not in detail
    assert "private transport error" not in detail
    assert "private connect error" not in detail


import socket
