import json
import sqlite3
from threading import RLock
from urllib.parse import urlparse

from keyring.errors import KeyringError
from pydantic import SecretStr, ValidationError

from capital_compass.configuration.config import SECRET_FIELDS, Settings
from capital_compass.core.schemas import AppSettingsUpdate, ConnectionOptions, ModelPreference
from capital_compass.data.history import History
from capital_compass.integrations.providers import require_local_provider, validate_provider_url
from capital_compass.security.secure_storage import StorageProtectionError
from capital_compass.security.secure_storage import credentials as keyring


class SavedSettings(ConnectionOptions):
    remote_api_key: SecretStr = SecretStr("")
    plaid_secret: SecretStr = SecretStr("")
    tavily_api_key: SecretStr = SecretStr("")


class SettingsStore:
    service = "finance-agent.settings"
    username = "connection-settings"

    def __init__(self, base: Settings, history: History, load_saved: bool = True):
        self.current = base.model_copy(deep=True)
        self.history = history
        self.lock = RLock()
        if load_saved:
            payload = self._read()
            if payload:
                try:
                    saved = SavedSettings.model_validate_json(payload)
                except ValidationError as exc:
                    raise ValueError(
                        "Saved settings are invalid; repair the OS settings entry."
                    ) from exc
                self.current = Settings(**{**base.model_dump(), **saved.model_dump()})
                self._validate(self.current)

    def _read(self) -> str | None:
        try:
            return keyring.get_password(self.service, self.username)
        except KeyringError as exc:
            raise ValueError(
                "OS credential storage is unavailable; settings cannot be read."
            ) from exc

    def snapshot(self) -> Settings:
        with self.lock:
            return self.current.model_copy(deep=True)

    @staticmethod
    def _validate(settings: Settings):
        validate_provider_url(settings.ollama_base_url, "ollama")
        validate_provider_url(settings.remote_base_url, "remote", settings.remote_auth)
        if settings.plaid_redirect_uri:
            parsed = urlparse(settings.plaid_redirect_uri)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise ValueError("Plaid OAuth redirect must be an HTTPS URL without credentials.")

    def view(self) -> dict:
        with self.lock:
            options = {
                field: getattr(self.current, field) for field in ConnectionOptions.model_fields
            }
            return {
                "options": options,
                "model": self.history.model_preference().model_dump(mode="json"),
                "secrets": {
                    field: bool(getattr(self.current, field).get_secret_value())
                    for field in SECRET_FIELDS
                },
            }

    def preview(self, update: AppSettingsUpdate) -> Settings:
        with self.lock:
            values = self.current.model_dump()
            values.update(
                {field: getattr(update, field) for field in ConnectionOptions.model_fields}
            )
            for field in SECRET_FIELDS:
                replacement = getattr(update, field)
                clear = getattr(update, f"clear_{field}")
                if clear and replacement is not None:
                    raise ValueError(f"Choose replacement or removal for {field}, not both.")
                if clear:
                    values[field] = SecretStr("")
                elif replacement is not None:
                    values[field] = replacement
            candidate = Settings(**values)
            self._validate(candidate)
            return candidate

    def save(self, update: AppSettingsUpdate) -> dict:
        require_local_provider(update.provider)
        with self.lock:
            candidate = self.preview(update)
            payload = {field: getattr(candidate, field) for field in ConnectionOptions.model_fields}
            payload.update(
                {field: getattr(candidate, field).get_secret_value() for field in SECRET_FIELDS}
            )
            previous = self._read()
            try:
                keyring.set_password(self.service, self.username, json.dumps(payload))
            except KeyringError as exc:
                raise ValueError("Could not save settings to OS credential storage.") from exc
            try:
                self.history.save_model_preference(
                    ModelPreference(
                        provider=update.provider, model=update.model, metadata=update.metadata
                    )
                )
            except (sqlite3.Error, StorageProtectionError):
                try:
                    if previous is None:
                        keyring.delete_password(self.service, self.username)
                    else:
                        keyring.set_password(self.service, self.username, previous)
                except KeyringError as exc:
                    raise ValueError(
                        "Settings save failed and secure-store rollback failed."
                    ) from exc
                raise
            self.current = candidate
            return self.view()


def load_runtime_settings(base: Settings | None = None) -> Settings:
    base = base or Settings()
    return SettingsStore(base, History(base.history_db_path)).snapshot()
