"""Envelope keys for connection secrets.

A ``KeyProvider`` encrypts connection secret material with AES-256-GCM under a named key and binds every
ciphertext to its associated data, so a ciphertext copied to another row, tenant, provider or owner fails to
decrypt. The stored ``key_id`` names the key that produced a ciphertext; a future KMS provider adds key ids
without re-encrypting existing rows.
"""

from __future__ import annotations

from base64 import b64decode, b64encode
import binascii
from dataclasses import dataclass
from functools import cache
import json
import os
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from config import environment as envvars

ENVIRONMENT_KEY_ID = "env-hkdf-v1"
_ENVIRONMENT_KEY_INFO = b"agentflow:connections:secret-encryption:v1"
_NONCE_BYTES = 12


class ConnectionSecretDecryptionError(ValueError):
    """A ciphertext failed authentication: wrong key, wrong associated data, or tampering."""


@dataclass(frozen=True, slots=True)
class EncryptedSecret:
    """A ciphertext and the id of the key that produced it."""

    key_id: str
    ciphertext: str


@dataclass(frozen=True, slots=True)
class ConnectionSecretContext:
    """The row identity a connection secret is bound to through AES-GCM associated data."""

    tenant: str
    connection_id: str
    provider_id: str
    owner_kind: str
    owner_user_id: str | None

    def associated_data(self) -> bytes:
        for name in ("tenant", "connection_id", "provider_id", "owner_kind"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"connection secret context {name} must be a non-empty string")
        return json.dumps(
            {
                "v": 1,
                "tenant": self.tenant,
                "connection_id": self.connection_id,
                "provider_id": self.provider_id,
                "owner_kind": self.owner_kind,
                "owner_user_id": self.owner_user_id,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")


class KeyProvider(Protocol):
    """Encrypts and decrypts connection secrets under named keys."""

    @property
    def active_key_id(self) -> str: ...

    def encrypt(self, plaintext: bytes, *, associated_data: bytes) -> EncryptedSecret: ...

    def decrypt(self, secret: EncryptedSecret, *, associated_data: bytes) -> bytes: ...


class EnvironmentKeyProvider:
    """AES-256-GCM under a purpose key derived (HKDF-SHA256) from the platform ``ENCRYPTION_KEY``.

    The derived key is used only for connection secrets, so these ciphertexts never share a key with the values
    ``EncryptionService`` protects.
    """

    def __init__(self, master_key_hex: str | None) -> None:
        if not isinstance(master_key_hex, str) or not master_key_hex:
            raise ValueError("ENCRYPTION_KEY environment variable not set")
        try:
            master_key = bytes.fromhex(master_key_hex)
        except (ValueError, binascii.Error) as exc:
            raise ValueError(f"ENCRYPTION_KEY must be a valid hex string: {exc}") from exc
        if len(master_key) != 32:
            raise ValueError("ENCRYPTION_KEY must be 32 bytes (64 hex characters)")
        derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_ENVIRONMENT_KEY_INFO).derive(master_key)
        self._aesgcm = AESGCM(derived)

    @property
    def active_key_id(self) -> str:
        return ENVIRONMENT_KEY_ID

    def encrypt(self, plaintext: bytes, *, associated_data: bytes) -> EncryptedSecret:
        if not isinstance(plaintext, bytes) or not plaintext:
            raise ValueError("connection secret plaintext must be non-empty bytes")
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._aesgcm.encrypt(nonce, plaintext, associated_data)
        return EncryptedSecret(key_id=ENVIRONMENT_KEY_ID, ciphertext=b64encode(nonce + sealed).decode("ascii"))

    def decrypt(self, secret: EncryptedSecret, *, associated_data: bytes) -> bytes:
        if secret.key_id != ENVIRONMENT_KEY_ID:
            raise ConnectionSecretDecryptionError(f"Connection secret key {secret.key_id!r} is not available")
        try:
            raw = b64decode(secret.ciphertext, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ConnectionSecretDecryptionError("Connection secret ciphertext is not valid base64") from exc
        if len(raw) <= _NONCE_BYTES:
            raise ConnectionSecretDecryptionError("Connection secret ciphertext is truncated")
        try:
            return self._aesgcm.decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], associated_data)
        except InvalidTag:
            raise ConnectionSecretDecryptionError(
                "Connection secret failed authentication (wrong key, wrong binding, or tampered data)"
            ) from None


@cache
def get_key_provider() -> KeyProvider:
    """The process-wide connection key provider. Tests reset it with ``get_key_provider.cache_clear()``."""
    return EnvironmentKeyProvider(envvars.ENCRYPTION_KEY.get())


__all__ = [
    "ENVIRONMENT_KEY_ID",
    "ConnectionSecretContext",
    "ConnectionSecretDecryptionError",
    "EncryptedSecret",
    "EnvironmentKeyProvider",
    "KeyProvider",
    "get_key_provider",
]
