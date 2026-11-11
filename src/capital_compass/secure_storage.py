import base64
import binascii
import os
import sqlite3
from uuid import uuid4

import keyring
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from keyring.errors import KeyringError

_APPROVED_BACKENDS = frozenset({
    ("keyring.backends.Windows", "WinVaultKeyring"),
    ("keyring.backends.macOS", "Keyring"),
    ("keyring.backends.SecretService", "Keyring"),
    ("keyring.backends.kwallet", "DBusKeyring"),
    ("keyring.backends.kwallet", "DBusKeyringKWallet4"),
})


class StorageProtectionError(ValueError):
    pass


def secure_backend():
    backend = keyring.get_keyring()
    identity = (type(backend).__module__, type(backend).__name__)
    if identity not in _APPROVED_BACKENDS:
        raise StorageProtectionError(
            "OS credential storage must use Windows Credential Manager, macOS Keychain, "
            "Secret Service or KWallet directly. Plaintext, fallback and chained keyring "
            "backends are not allowed. Configure a supported native backend."
        )
    return backend


class CredentialStore:
    def get_password(self, service: str, username: str) -> str | None:
        return secure_backend().get_password(service, username)

    def set_password(self, service: str, username: str, password: str):
        secure_backend().set_password(service, username, password)

    def delete_password(self, service: str, username: str):
        secure_backend().delete_password(service, username)


credentials = CredentialStore()


class HistoryCipher:
    prefix = "encrypted:v1:"
    service = "capital-compass.history"

    def __init__(self, key_id: str, key: bytes):
        self.key_id = key_id
        self.cipher = AESGCM(key)

    @classmethod
    def open(cls, db: sqlite3.Connection) -> "HistoryCipher":
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        store = CredentialStore()
        try:
            if "storage_protection" in tables:
                row = db.execute(
                    "SELECT version,key_id FROM storage_protection WHERE id=1"
                ).fetchone()
                if (
                    row is None or row["version"] != 1
                    or not isinstance(row["key_id"], str) or not row["key_id"]
                ):
                    raise StorageProtectionError("History encryption metadata is invalid or unsupported.")
                key_id = row["key_id"]
                encoded = store.get_password(cls.service, key_id)
                if encoded is None:
                    raise StorageProtectionError(
                        "The history encryption key is missing from OS credential storage. "
                        "Restore the original key or choose a new HISTORY_DB_PATH. "
                        "Existing history has not been reset."
                    )
                try:
                    key = base64.b64decode(encoded, altchars=b"-_", validate=True)
                    if len(key) != 32:
                        raise ValueError("Invalid key length")
                except (ValueError, binascii.Error) as exc:
                    raise StorageProtectionError("The stored history encryption key is invalid.") from exc
            else:
                if tables.intersection({"conversations", "turns", "executions", "preferences"}):
                    raise StorageProtectionError(
                        "This history database uses an older unencrypted format. "
                        "Choose a new HISTORY_DB_PATH. No migration or deletion was performed."
                    )
                key_id = str(uuid4())
                key = AESGCM.generate_key(bit_length=256)
                store.set_password(cls.service, key_id, base64.urlsafe_b64encode(key).decode("ascii"))
                db.execute(
                    "CREATE TABLE storage_protection "
                    "(id INTEGER PRIMARY KEY CHECK(id=1),version INTEGER NOT NULL,key_id TEXT NOT NULL)"
                )
                db.execute("INSERT INTO storage_protection VALUES(1,1,?)", (key_id,))
        except KeyringError as exc:
            raise StorageProtectionError(
                "OS credential storage is unavailable; encrypted history cannot be opened."
            ) from exc
        return cls(key_id, key)

    def check_database(self, db: sqlite3.Connection):
        row = db.execute("SELECT version,key_id FROM storage_protection WHERE id=1").fetchone()
        if row is None or row["version"] != 1 or row["key_id"] != self.key_id:
            raise StorageProtectionError("History encryption identity changed; restart the application.")

    def encrypt(self, value: str, scope: str) -> str:
        nonce = os.urandom(12)
        ciphertext = self.cipher.encrypt(nonce, value.encode("utf-8"), scope.encode("utf-8"))
        return self.prefix + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")

    def decrypt(self, value: str, scope: str) -> str:
        if not isinstance(value, str) or not value.startswith(self.prefix):
            raise StorageProtectionError("History contains an unencrypted or invalid protected field.")
        try:
            data = base64.b64decode(
                value[len(self.prefix):], altchars=b"-_", validate=True
            )
            return self.cipher.decrypt(data[:12], data[12:], scope.encode("utf-8")).decode("utf-8")
        except (InvalidTag, ValueError, binascii.Error) as exc:
            raise StorageProtectionError(
                "History decryption failed. The protected field was damaged, moved or encrypted "
                "with another key. No plaintext fallback is allowed."
            ) from exc
