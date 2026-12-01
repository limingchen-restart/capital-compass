import json

import httpx
import pytest
from azure.core.exceptions import ClientAuthenticationError

from capital_compass.configuration.config import Settings
from capital_compass.integrations import providers


def settings(**kwargs):
    return Settings(
        remote_auth="azure_cli",
        remote_api_key="",
        remote_base_url=kwargs.pop(
            "remote_base_url", "https://test-resource.services.ai.azure.com/openai/v1"
        ),
        remote_models="",
        **kwargs,
    )


def test_azure_cli_auth_used_for_each_request(monkeypatch):
    token_calls = []
    factory_calls = []

    def credential(**kwargs):
        factory_calls.append(kwargs)
        return "cli-credential"

    def token_factory(credential, scope):
        assert credential == "cli-credential"
        assert scope == "https://ai.azure.com/.default"

        def token():
            token_calls.append(True)
            return f"fake-token-{len(token_calls)}"

        return token

    monkeypatch.setattr(providers, "AzureCliCredential", credential)
    monkeypatch.setattr(providers, "get_bearer_token_provider", token_factory)
    original_client = httpx.Client
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "deployment"}]})
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "done"}}]}
        )

    monkeypatch.setattr(
        providers.httpx,
        "Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    provider = providers.Provider(settings(), "remote")
    assert provider.models() == ["deployment"]
    assert provider.complete("deployment", [], [])["content"] == "done"
    assert len(token_calls) == 2
    assert factory_calls == [{"process_timeout": 15}]
    assert requests[0].headers["authorization"].endswith("fake-token-1")
    assert requests[1].headers["authorization"].endswith("fake-token-2")
    assert json.loads(requests[1].content)["model"] == "deployment"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/openai/v1",
        "http://test-resource.services.ai.azure.com/openai/v1",
        "https://test-resource.services.ai.azure.com/api/projects/project",
        "https://test-resource.services.ai.azure.com:8080/openai/v1",
        "https://test-resource.services.ai.azure.com.evil.example/openai/v1",
    ],
)
def test_azure_cli_rejects_unsafe_or_project_endpoint(monkeypatch, url):
    monkeypatch.setattr(
        providers, "AzureCliCredential", lambda **kwargs: pytest.fail("Credential requested")
    )
    with pytest.raises(ValueError):
        providers.Provider(settings(remote_base_url=url), "remote")


def test_cli_login_failure_is_actionable_without_private_details(monkeypatch):
    def token_factory(*args):
        def token():
            raise ClientAuthenticationError("private CLI details")

        return token

    monkeypatch.setattr(providers, "get_bearer_token_provider", token_factory)
    provider = providers.Provider(settings(), "remote")
    with pytest.raises(ValueError, match="az login") as error:
        provider._headers()
    assert "private" not in str(error.value)


def test_ollama_ignores_remote_auth_mode(monkeypatch):
    monkeypatch.setattr(
        providers, "AzureCliCredential", lambda **kwargs: pytest.fail("Ollama used Azure auth")
    )
    provider = providers.Provider(settings(), "ollama")
    assert provider._headers()["Authorization"].endswith("ollama")
