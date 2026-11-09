import httpx
import pytest

from capital_compass import brokers, providers
from capital_compass.config import Settings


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
