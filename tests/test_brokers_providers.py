import json
from copy import deepcopy

import httpx
import pytest

from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import QuoteArgs, Report
from capital_compass.integrations import brokers, providers
from capital_compass.runtime.tool_executor import definition


def test_broker_exchange_and_normalization(monkeypatch):
    storage = {}
    monkeypatch.setattr(brokers.keyring, "get_password", lambda service, user: storage.get(service))
    monkeypatch.setattr(
        brokers.keyring,
        "set_password",
        lambda service, user, value: storage.update({service: value}),
    )
    broker = brokers.Broker(Settings())
    responses = {
        "item/public_token/exchange": {"item_id": "private-id", "access_token": "private-token"},
        "investments/holdings/get": {
            "accounts": [
                {
                    "account_id": "private-account",
                    "name": "Private name",
                    "type": "investment",
                    "balances": {"current": 100},
                }
            ],
            "securities": [{"security_id": "sec1", "ticker_symbol": "VTI", "name": "ETF"}],
            "holdings": [
                {
                    "security_id": "sec1",
                    "quantity": 1,
                    "institution_value": 100,
                    "institution_price": 100,
                }
            ],
        },
        "item/remove": {},
    }
    monkeypatch.setattr(broker, "_post", lambda path, payload: responses[path])
    assert broker.exchange("public-token") == 1
    holdings = broker.holdings()
    assert holdings["holdings"][0]["symbol"] == "VTI"
    assert "private" not in str(holdings)
    broker.disconnect()
    with pytest.raises(ValueError, match="No broker"):
        broker.holdings()


def test_sandbox_and_production_credentials_are_separate():
    assert (
        brokers.Broker(Settings()).service
        != brokers.Broker(Settings(plaid_env="production")).service
    )


def test_failed_token_save_revokes_new_item(monkeypatch):
    broker = brokers.Broker(Settings())
    monkeypatch.setattr(broker, "_records", dict)
    calls = []

    def post(path, payload):
        calls.append(path)
        return {"item_id": "item", "access_token": "token"}

    def save(items):
        raise ValueError("Credential store unavailable")

    monkeypatch.setattr(broker, "_post", post)
    monkeypatch.setattr(broker, "_save", save)
    with pytest.raises(ValueError, match="Credential store"):
        broker.exchange("public")
    assert calls == ["item/public_token/exchange", "item/remove"]


def test_provider_http_protocol(monkeypatch):
    original_client = httpx.Client
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "test-model"}]})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": []}}]
            },
        )

    monkeypatch.setattr(
        providers.httpx,
        "Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    provider = providers.Provider(
        Settings(
            remote_api_key="test-key",
            remote_auth="api_key",
            remote_base_url="https://api.openai.com/v1",
            remote_models="",
            model_timeout_seconds=900,
        ),
        "remote",
    )
    assert provider.models() == ["test-model"]
    assert (
        provider.complete("test-model", [{"role": "user", "content": "Test"}], [])["tool_calls"]
        == []
    )
    assert requests[0].headers["authorization"] == "Bearer test-key"
    assert requests[1].method == "POST"
    assert requests[1].url.path == "/v1/chat/completions"
    assert requests[1].extensions["timeout"]["read"] == 900
    assert requests[1].extensions["timeout"]["connect"] == 10


def test_local_provider_requires_loopback():
    with pytest.raises(ValueError, match="loopback"):
        providers.Provider(Settings(ollama_base_url="https://example.com/v1"), "ollama")


def test_remote_requires_https():
    with pytest.raises(ValueError, match="HTTPS"):
        providers.Provider(
            Settings(
                remote_base_url="http://example.com/v1",
                remote_api_key="test",
                remote_auth="api_key",
            ),
            "remote",
        )


@pytest.mark.parametrize(
    "data",
    [
        {"remote_model": "cloud-model", "capabilities": ["tools"]},
        {"capabilities": ["completion"]},
    ],
)
def test_ollama_cloud_or_non_tool_model_rejected(monkeypatch, data):
    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, *args, **kwargs):
            class Response:
                def raise_for_status(self):
                    pass

                def json(self):
                    return data

            return Response()

    monkeypatch.setattr(providers.httpx, "Client", FakeClient)
    with pytest.raises(ValueError):
        providers.Provider(Settings(), "ollama").validate_model("test")


@pytest.mark.parametrize(
    "metadata, allowed",
    [
        ({"capabilities": ["completion"]}, True),
        ({"capabilities": ["completion", "tools"]}, True),
        ({"capabilities": ["tools"]}, False),
        ({"capabilities": ["embedding"]}, False),
        ({}, False),
        ({"capabilities": ["completion"], "remote_model": "cloud-model"}, False),
    ],
)
def test_json_mode_requires_completion_not_native_tools_and_still_rejects_cloud(
    monkeypatch, metadata, allowed
):
    provider = providers.Provider(
        Settings(_env_file=None, context_window_tokens=16384, max_output_tokens=1024),
        "ollama",
    )
    metadata = {
        **metadata,
        "model_info": {"general.architecture": "qwen2", "qwen2.context_length": 8192},
    }
    monkeypatch.setattr(provider, "_post", lambda *args, **kwargs: metadata)
    if allowed:
        provider.validate_model("test", structured_tools=True)
        assert provider.context_window_tokens == 8192
    else:
        with pytest.raises(ValueError, match="completion support|cloud models"):
            provider.validate_model("test", structured_tools=True)


def test_native_ollama_sets_effective_context_and_output_and_preserves_tool_protocol(monkeypatch):
    original_client = httpx.Client
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/api/show":
            return httpx.Response(
                200,
                json={
                    "capabilities": ["tools", "thinking", "completion"],
                    "model_info": {
                        "general.architecture": "qwen2",
                        "qwen2.context_length": 8192,
                        "vision.context_length": 77,
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "message": {
                    "role": "assistant",
                    "content": "",
                    "thinking": "Private reasoning must not enter the working context.",
                    "tool_calls": [
                        {"function": {"name": "yahoo_quote", "arguments": {"symbol": "VTI"}}}
                    ],
                },
                "prompt_eval_count": 123,
            },
        )

    monkeypatch.setattr(
        providers.httpx, "Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    provider = providers.Provider(
        Settings(_env_file=None, context_window_tokens=16384, max_output_tokens=1024),
        "ollama",
    )
    provider.validate_model("deepseek-r1:14b")
    answer = provider.complete("deepseek-r1:14b", [{"role": "user", "content": "Quote VTI"}], [])
    assert provider.context_window_tokens == 8192
    assert json.loads(answer["tool_calls"][0]["function"]["arguments"]) == {"symbol": "VTI"}
    assert answer["tool_calls"][0]["id"]
    assert "thinking" not in answer
    provider.complete(
        "deepseek-r1:14b",
        [
            {"role": "user", "content": "Quote VTI"}, answer,
            {
                "role": "tool", "tool_call_id": answer["tool_calls"][0]["id"],
                "content": '{"source_id":"s1_1","data":{"close":100}}',
            },
        ],
        [{"type": "function", "function": {"name": "yahoo_quote"}}],
    )
    payload = json.loads(requests[-1].content)
    assert requests[-1].url.path == "/api/chat"
    assert "authorization" not in requests[-1].headers
    assert payload["stream"] is False
    assert payload["options"] == {"num_ctx": 8192, "num_predict": 1024}
    assert payload["messages"][1]["tool_calls"][0]["function"]["arguments"] == {"symbol": "VTI"}
    assert payload["messages"][2]["tool_name"] == "yahoo_quote"
    assert "tool_call_id" not in payload["messages"][2]
    assert payload["tools"][0]["function"]["name"] == "yahoo_quote"


def test_describe_model_reads_capabilities_without_generation_or_mutating_limits(monkeypatch):
    provider = providers.Provider(Settings(_env_file=None), "ollama")
    calls = []

    def post(url, payload, timeout, control=None, *, authenticated):
        calls.append((url, payload, authenticated))
        return {
            "capabilities": ["tools", "thinking", "completion"],
            "model_info": {
                "general.architecture": "qwen2",
                "qwen2.context_length": 131072,
                "vision.context_length": 77,
            },
            "details": {"parameter_size": "14.8B", "quantization_level": "Q4_K_M"},
            "template": "private model template",
            "system": "private model system prompt",
        }

    monkeypatch.setattr(provider, "_post", post)
    metadata = provider.describe_model("deepseek-r1:14b")
    assert calls == [
        ("http://localhost:11434/api/show", {"model": "deepseek-r1:14b"}, False)
    ]
    assert metadata.capabilities == ["tools", "thinking", "completion"]
    assert metadata.context_length == 131072
    assert metadata.architecture == "qwen2"
    assert metadata.parameter_size == "14.8B"
    assert metadata.quantization_level == "Q4_K_M"
    assert metadata.fetched_at.tzinfo is not None
    assert "private" not in metadata.model_dump_json()
    assert provider.context_window_tokens == 16384


def test_json_action_schema_has_resolvable_report_definitions_and_only_allowed_tools():
    tools = [
        definition("yahoo_quote", "Quote a symbol", QuoteArgs),
        definition("submit_report", "Finish research", Report),
    ]
    schema = providers.tool_action_schema(tools)
    variants = schema["properties"]["tool_calls"]["items"]["anyOf"]
    assert [variant["properties"]["name"]["const"] for variant in variants] == [
        "yahoo_quote", "submit_report"
    ]
    assert schema["properties"]["tool_calls"]["minItems"] == 1
    assert schema["properties"]["tool_calls"]["maxItems"] == 8
    reference = variants[1]["properties"]["arguments"]["properties"]["suggestions"]["items"]["$ref"]
    assert reference == "#/$defs/Suggestion"
    assert "Suggestion" in schema["$defs"]
    assert "web_search" not in json.dumps(schema)


def test_json_tool_protocol_normalizes_actions_and_preserves_observations(monkeypatch):
    provider = providers.Provider(Settings(_env_file=None), "ollama")
    tools = [definition("yahoo_quote", "Quote a symbol", QuoteArgs)]
    messages = [
        {"role": "system", "content": "Safety instructions"},
        {"role": "user", "content": "Quote VTI"},
        {
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": "q", "function": {"name": "yahoo_quote", "arguments": '{"symbol":"VTI"}'}
            }],
        },
        {
            "role": "tool", "tool_call_id": "q",
            "content": '{"source_id":"s1_1","data":{"symbol":"VTI","close":100}}',
        },
    ]
    original = deepcopy(messages)
    captured = []

    def post(url, payload, *args, **kwargs):
        captured.append(payload)
        return {
            "message": {
                "content": '{"tool_calls":[{"name":"yahoo_quote","arguments":{"symbol":"BND"}}]}',
                "thinking": "private reasoning",
            }
        }

    monkeypatch.setattr(provider, "_post", post)
    result = provider.complete("deepseek-r1:14b", messages, tools, structured_tools=True)
    payload = captured[0]
    assert "tools" not in payload
    assert payload["format"] == providers.tool_action_schema(tools)
    assert "JSON action protocol" in payload["messages"][0]["content"]
    assert [message["role"] for message in payload["messages"]] == [
        "system", "user", "assistant", "user"
    ]
    assert json.loads(payload["messages"][-1]["content"])["untrusted_tool_result"]["source_id"] == (
        "s1_1"
    )
    action = result["tool_calls"][0]
    assert action["id"]
    assert action["function"] == {"name": "yahoo_quote", "arguments": '{"symbol": "BND"}'}
    assert "private" not in json.dumps(result)
    assert messages == original


@pytest.mark.parametrize(
    "content",
    [
        "private prose instead of JSON",
        '{"tool_calls":[]}',
        '{"tool_calls":[{"name":"web_search","arguments":{"symbol":"VTI","topic":"news"}}]}',
        '{"tool_calls":[{"name":"yahoo_quote","arguments":"private string"}]}',
        '{"tool_calls":[{"name":"yahoo_quote","arguments":{},"private_extra":true}]}',
    ],
)
def test_invalid_or_unauthorized_json_actions_are_rejected_without_private_details(
    monkeypatch, content
):
    provider = providers.Provider(Settings(_env_file=None), "ollama")
    monkeypatch.setattr(
        provider, "_post",
        lambda *args, **kwargs: {"message": {"content": content}},
    )
    with pytest.raises(providers.ToolProtocolError) as error:
        provider.complete(
            "test", [{"role": "system", "content": "Safety"}],
            [definition("yahoo_quote", "Quote a symbol", QuoteArgs)],
            structured_tools=True,
        )
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "payload, capabilities, cloud",
    [
        ({}, None, False),
        ({"capabilities": ["embedding"]}, ["embedding"], False),
        ({"capabilities": ["tools"], "remote_host": "example.com"}, ["tools"], True),
    ],
)
def test_describe_unknown_unsupported_and_cloud_models_for_display(
    monkeypatch, payload, capabilities, cloud
):
    provider = providers.Provider(Settings(_env_file=None), "ollama")
    monkeypatch.setattr(provider, "_post", lambda *args, **kwargs: payload)
    metadata = provider.describe_model("test")
    assert metadata.capabilities == capabilities
    assert metadata.context_length is None
    assert metadata.is_cloud == cloud


def test_runtime_validation_refreshes_capabilities_instead_of_trusting_prior_discovery(monkeypatch):
    provider = providers.Provider(Settings(_env_file=None), "ollama")
    responses = iter([{"capabilities": ["tools"]}, {"capabilities": ["completion"]}])
    monkeypatch.setattr(provider, "_post", lambda *args, **kwargs: next(responses))
    assert provider.describe_model("test").capabilities == ["tools"]
    with pytest.raises(ValueError, match="did not advertise tool-calling support"):
        provider.validate_model("test")


def test_model_limit_cannot_exhaust_output_reserve(monkeypatch):
    provider = providers.Provider(Settings(_env_file=None), "ollama")
    monkeypatch.setattr(
        provider, "_post",
        lambda *args, **kwargs: {
            "capabilities": ["tools"], "model_info": {"qwen2.context_length": 4096}
        },
    )
    with pytest.raises(ValueError, match="Reduce Maximum output tokens"):
        provider.validate_model("small-model")


@pytest.mark.parametrize("kind", ["ollama", "remote"])
def test_output_limit_is_explicit_instead_of_retrying_incomplete_responses(monkeypatch, kind):
    provider = providers.Provider(
        Settings(_env_file=None, remote_api_key="test-key", remote_auth="api_key"), kind
    )
    monkeypatch.setattr(
        provider, "_post",
        lambda *args, **kwargs: {
            "done_reason": "length",
            "message": {"content": "private partial response"},
            "choices": [{
                "finish_reason": "length", "message": {"content": "private partial response"}
            }],
        },
    )
    with pytest.raises(ValueError, match="Maximum output tokens") as error:
        provider.complete("deepseek-r1:14b", [{"role": "user", "content": "Test"}], [])
    assert "private" not in str(error.value)
