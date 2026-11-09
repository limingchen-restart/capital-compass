from collections.abc import Callable
from urllib.parse import urlparse

import httpx
from azure.core.exceptions import ClientAuthenticationError
from azure.identity import AzureCliCredential, get_bearer_token_provider

from capital_compass.cancellation import RunControl
from capital_compass.config import Settings


def validate_provider_url(url: str, kind: str, remote_auth: str = "api_key") -> None:
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("API base URL has an invalid host or port.") from exc
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("API base URLs must have a host and no credentials, query or fragment.")
    if kind == "ollama" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("Ollama must use a loopback URL. Use remote for external endpoints.")
    if parsed.scheme not in ("http", "https") or (
        kind == "remote"
        and parsed.scheme != "https"
        and parsed.hostname not in ("localhost", "127.0.0.1", "::1")
    ):
        raise ValueError("Remote endpoints require HTTPS, except loopback test servers.")
    if (
        kind == "remote"
        and remote_auth == "azure_cli"
        and (
            not parsed.hostname.endswith((".services.ai.azure.com", ".openai.azure.com"))
            or port not in (None, 443)
            or parsed.path.rstrip("/") != "/openai/v1"
        )
    ):
        raise ValueError(
            "Azure CLI authentication requires a public Azure inference URL ending in "
            "/openai/v1, not an /api/projects URL."
        )


class Provider:
    def __init__(self, settings: Settings, kind: str):
        self.kind = kind
        self.base_url = (
            settings.ollama_base_url if kind == "ollama" else settings.remote_base_url
        ).rstrip("/")
        validate_provider_url(self.base_url, kind, settings.remote_auth)
        key = "ollama" if kind == "ollama" else settings.remote_api_key.get_secret_value()
        self.token_provider: Callable[[], str] | None = None
        if kind == "remote" and settings.remote_auth == "azure_cli":
            self.token_provider = get_bearer_token_provider(
                AzureCliCredential(process_timeout=15), "https://ai.azure.com/.default"
            )
        elif not key:
            raise ValueError(
                "Configure the remote API key in Settings (or REMOTE_API_KEY in .env), "
                "or select Azure CLI authentication."
            )
        self.api_key = key
        self.configured_models = settings.remote_models if kind == "remote" else ""
        self.timeout_seconds = settings.model_timeout_seconds

    def _headers(self) -> dict[str, str]:
        if self.token_provider is None:
            token = self.api_key
        else:
            try:
                token = self.token_provider()
            except ClientAuthenticationError as exc:
                raise ValueError(
                    "Azure CLI authentication failed. Install Azure CLI, run az login "
                    "for the resource's tenant, and try again. The app does not log you in."
                ) from exc
        return {"Authorization": f"Bearer {token}"}

    def _post(
        self,
        url: str,
        payload: dict,
        timeout: float,
        control: RunControl | None = None,
        *,
        authenticated: bool = True,
    ) -> dict:
        headers = (
            (control.call(self._headers) if control is not None else self._headers())
            if authenticated
            else {}
        )
        if control is not None:

            async def request():
                async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10)) as client:
                    response = await client.post(url, headers=headers, json=payload)
                    response.raise_for_status()
                    return response.json()

            return control.run_async(request)
        with httpx.Client(timeout=httpx.Timeout(timeout, connect=10)) as client:
            response = client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            return response.json()

    def validate_model(self, model: str, control: RunControl | None = None) -> None:
        if self.kind != "ollama":
            return
        data = self._post(
            f"{self.base_url.removesuffix('/v1')}/api/show",
            {"model": model},
            30,
            control,
            authenticated=False,
        )
        if data.get("remote_model") or data.get("remote_host") or "cloud" in model.lower():
            raise ValueError("Ollama cloud models require the remote provider and remote consent.")
        if "tools" not in data.get("capabilities", []):
            raise ValueError("Select an Ollama model with tool-calling support.")

    def models(self) -> list[str]:
        if self.configured_models:
            return [m.strip() for m in self.configured_models.split(",") if m.strip()]
        with httpx.Client(timeout=30) as client:
            response = client.get(f"{self.base_url}/models", headers=self._headers())
            response.raise_for_status()
            return sorted(item["id"] for item in response.json()["data"])

    def complete(
        self,
        model: str,
        messages: list[dict],
        tools: list[dict],
        control: RunControl | None = None,
    ) -> dict:
        data = self._post(
            f"{self.base_url}/chat/completions",
            {"model": model, "messages": messages, "tools": tools},
            self.timeout_seconds,
            control,
        )
        return data["choices"][0]["message"]
