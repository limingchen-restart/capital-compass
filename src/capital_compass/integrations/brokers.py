import json
from datetime import UTC, datetime
from threading import RLock

import httpx
from keyring.errors import KeyringError
from pydantic import SecretStr, ValidationError

from capital_compass.configuration.config import Settings
from capital_compass.core.schemas import StrictModel
from capital_compass.security.secure_storage import credentials as keyring


class SavedBroker(StrictModel):
    access_token: SecretStr
    institution_name: str | None = None
    institution_id: str | None = None
    linked_at: str | None = None


class Broker:
    """Plaid Investments only: no order-placement endpoints."""

    lock = RLock()
    username = "linked-items"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.service = f"finance-agent.plaid.{settings.plaid_env}"

    def _records(self) -> dict[str, SavedBroker]:
        try:
            value = keyring.get_password(self.service, self.username)
        except KeyringError as exc:
            raise ValueError("OS credential storage is unavailable.") from exc
        try:
            payload = json.loads(value) if value else {}
            if not isinstance(payload, dict):
                raise TypeError("Invalid credential format")
            if payload.get("version") == 2:
                records = payload["items"]
                if not isinstance(records, dict):
                    raise TypeError("Invalid broker records")
                return {
                    item_id: SavedBroker.model_validate(record)
                    for item_id, record in records.items()
                }
            if all(isinstance(token, str) for token in payload.values()):
                return {
                    item_id: SavedBroker(access_token=token) for item_id, token in payload.items()
                }
            raise ValueError("Invalid credential format")
        except (ValueError, TypeError, KeyError, ValidationError) as exc:
            raise ValueError(
                "Broker credential storage is invalid; repair the OS credential entry."
            ) from exc

    def _items(self) -> dict[str, str]:
        return {
            item_id: record.access_token.get_secret_value()
            for item_id, record in self._records().items()
        }

    def _save(self, items: dict[str, SavedBroker]) -> None:
        payload = {
            "version": 2,
            "items": {
                item_id: {
                    **record.model_dump(exclude={"access_token"}),
                    "access_token": record.access_token.get_secret_value(),
                }
                for item_id, record in items.items()
            },
        }
        try:
            keyring.set_password(self.service, self.username, json.dumps(payload))
        except KeyringError as exc:
            raise ValueError("Could not save broker tokens in OS credential storage.") from exc

    def _post(self, path: str, payload: dict) -> dict:
        if not self.settings.plaid_client_id or not self.settings.plaid_secret.get_secret_value():
            raise ValueError(
                "Broker connection is not configured. Set PLAID_CLIENT_ID and PLAID_SECRET "
                "in Settings > Brokers using your Plaid dashboard credentials and save, "
                "or provide them through process environment variables for this session."
            )
        with httpx.Client(timeout=45) as client:
            response = client.post(
                f"https://{self.settings.plaid_env}.plaid.com/{path}",
                json={
                    "client_id": self.settings.plaid_client_id,
                    "secret": self.settings.plaid_secret.get_secret_value(),
                    **payload,
                },
            )
            if response.is_error:
                error = response.json()
                # Do not echo payloads, tokens or institution credentials.
                raise ValueError(f"Plaid request failed: {error.get('error_code', 'UNKNOWN')}")
            return response.json()

    def link_token(self) -> str:
        payload = {
            "user": {"client_user_id": "finance-agent-local-user"},
            "client_name": "CapitalCompass",
            "products": ["investments"],
            "country_codes": ["US"],
            "language": "en",
        }
        if self.settings.plaid_redirect_uri:
            payload["redirect_uri"] = self.settings.plaid_redirect_uri
        return self._post("link/token/create", payload)["link_token"]

    def exchange(
        self,
        public_token: str,
        institution_name: str | None = None,
        institution_id: str | None = None,
    ) -> int:
        # Read credential store first so unsupported storage fails before exchange.
        with self.lock:
            items = self._records()
            result = self._post("item/public_token/exchange", {"public_token": public_token})
            items[result["item_id"]] = SavedBroker(
                access_token=result["access_token"],
                institution_name=institution_name,
                institution_id=institution_id,
                linked_at=datetime.now(UTC).isoformat(),
            )
            try:
                self._save(items)
            except ValueError:
                self._post("item/remove", {"access_token": result["access_token"]})
                raise
            return len(items)

    def disconnect(self) -> None:
        with self.lock:
            items = self._records()
            for item_id, record in list(items.items()):
                self._post("item/remove", {"access_token": record.access_token.get_secret_value()})
                del items[item_id]
                self._save(items)

    def connections(self) -> list[dict]:
        return [
            {
                "name": record.institution_name or f"Broker connection {index} (name not saved)",
                "status": "saved",
                "linked_at": record.linked_at,
                "name_available": record.institution_name is not None,
            }
            for index, record in enumerate(self._records().values(), start=1)
        ]

    def refresh_connections(self) -> list[dict]:
        with self.lock:
            records = self._records()
            for record in records.values():
                item = self._post(
                    "item/get", {"access_token": record.access_token.get_secret_value()}
                )["item"]
                institution_id = item.get("institution_id")
                if institution_id:
                    institution = self._post(
                        "institutions/get_by_id",
                        {"institution_id": institution_id, "country_codes": ["US"]},
                    )["institution"]
                    record.institution_name = institution["name"]
                    record.institution_id = institution_id
            self._save(records)
            return self.connections()

    def holdings(self) -> dict:
        items = self._items()
        if not items:
            raise ValueError("No broker connected. Use Connect broker in the web UI.")
        accounts, holdings = [], []
        for token in items.values():
            data = self._post("investments/holdings/get", {"access_token": token})
            securities = {s["security_id"]: s for s in data["securities"]}
            # Intentionally exclude account IDs, names, masks and access tokens.
            accounts.extend(
                {
                    "type": a["type"],
                    "subtype": a.get("subtype"),
                    "balances": a["balances"],
                }
                for a in data["accounts"]
            )
            for holding in data["holdings"]:
                security = securities.get(holding["security_id"], {})
                holdings.append(
                    {
                        "symbol": security.get("ticker_symbol"),
                        "name": security.get("name"),
                        "type": security.get("type"),
                        "quantity": holding["quantity"],
                        "value": holding["institution_value"],
                        "price": holding["institution_price"],
                        "price_as_of": holding.get("institution_price_as_of"),
                        "cost_basis": holding.get("cost_basis"),
                        "currency": holding.get("iso_currency_code"),
                    }
                )
        return {"accounts": accounts, "holdings": holdings}
