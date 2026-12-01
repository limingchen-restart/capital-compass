import socket
from urllib.parse import urlparse

import httpx

from capital_compass.configuration.config import Settings
from capital_compass.integrations.providers import is_context_error


def upstream_message(exc: httpx.HTTPError, settings: Settings) -> str:
    """Describe failures without echoing response bodies, URLs, keys or prompts."""
    host = exc.request.url.host
    local_model = host == urlparse(settings.ollama_base_url).hostname
    if local_model:
        service = "Ollama"
    elif host.endswith(".plaid.com"):
        service = "Plaid"
    elif host == "api.tavily.com":
        service = "Tavily"
    else:
        service = "Remote model provider"

    if isinstance(exc, httpx.TimeoutException):
        if service in ("Ollama", "Remote model provider"):
            return (
                f"{service} timed out waiting for a response. Model loading or generation "
                "may be slow. Try a smaller model or increase MODEL_TIMEOUT_SECONDS in .env, "
                "then restart the server. Research was not completed."
            )
        return (
            f"{service} timed out. Check network access and service availability, then try again."
        )
    if isinstance(exc, httpx.ConnectError):
        current: BaseException | None = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, socket.gaierror):
                return (
                    f"Cannot resolve {service} hostname (DNS). Check the exact model inference "
                    "endpoint in the deployment's Consume / View code page. If the resource "
                    "uses a private endpoint, connect to its VPN/network and configured DNS. "
                    "Restart the app after correcting REMOTE_BASE_URL."
                )
            current = current.__cause__ or current.__context__
        if local_model:
            return (
                "Cannot connect to Ollama. Start Ollama and check OLLAMA_BASE_URL in .env. "
                "Restart the app after changing configuration."
            )
        return f"Cannot connect to {service}. Check network, proxy and TLS configuration."
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if local_model and is_context_error(exc):
            return (
                "Ollama rejected the model context size. Try Compact context, a shorter "
                "question, or adjust Context window tokens / Maximum output tokens in "
                "Settings > Research. The model's advertised maximum may exceed its "
                "active context allocation."
            )
        if local_model and status == 400:
            return (
                "Ollama rejected the chat request (HTTP 400). Check Ollama's server logs "
                "for the cause; tool-call parsing, the model template, or context limits "
                "can cause this. Update Ollama and verify the installed model's tools "
                "capability. Context shrinking does not fix template/tool parsing errors."
            )
        if status in (401, 403):
            return (
                f"{service} rejected authentication (HTTP {status}). Check credentials and access."
            )
        if status == 404:
            return (
                f"{service} returned HTTP 404. Check the configured API base URL "
                "and exact model ID; for Ollama, pull the model first."
            )
        if status == 429:
            return (
                f"{service} rate limit or quota exceeded (HTTP 429). Check quota and retry later."
            )
        return f"{service} returned HTTP {status}. Check service logs and model/tool compatibility."
    return f"{service} request failed ({type(exc).__name__}). Check service connectivity."
