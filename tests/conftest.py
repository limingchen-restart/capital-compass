import pytest

from capital_compass.configuration.config import Settings
from capital_compass.security import secure_storage


class MemoryKeyring:
    def __init__(self):
        self.entries = {}

    def get_password(self, service, username):
        return self.entries.get((service, username))

    def set_password(self, service, username, password):
        self.entries[service, username] = password

    def delete_password(self, service, username):
        del self.entries[service, username]


@pytest.fixture(autouse=True)
def isolated_credentials(monkeypatch, tmp_path):
    backend = MemoryKeyring()
    monkeypatch.setattr(secure_storage.keyring, "get_keyring", lambda: backend)
    monkeypatch.setattr(
        secure_storage, "_APPROVED_BACKENDS",
        secure_storage._APPROVED_BACKENDS | {(type(backend).__module__, type(backend).__name__)},
    )
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("HISTORY_DB_PATH", str(tmp_path / "default-history.sqlite3"))
    return backend
