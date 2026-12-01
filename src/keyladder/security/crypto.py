"""Envelope encryption for provider secrets.

* Each secret gets a fresh random 256-bit data key (DEK) and is sealed with AES-256-GCM (12-byte random
  nonce). The associated data binds the ciphertext to ``credential id | provider slug | secret version``,
  so a ciphertext copied onto another credential row (or replayed at an older version) fails to decrypt.
* The DEK is wrapped with the master key (key-encryption key, KEK) using AES-256-GCM; its associated data
  binds ``kek id | credential id | secret version``.
* ``kek_id`` is a short, non-reversible identifier of the master key (HMAC of a fixed label), recorded with
  every wrapped DEK so a wrong key is detected before any decryption is attempted.
* A small encrypted *canary* stored in ``master_key_state`` lets the process verify the loaded master key
  even when no credentials exist yet.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY_BYTES = 32
NONCE_BYTES = 12
CANARY_PLAINTEXT = b"keyladder-master-key-canary-v1"
_CANARY_AAD = b"keyladder:canary:v1"


class CryptoError(Exception):
    """Base class for key and secret errors. Messages never contain key material."""


class MasterKeyError(CryptoError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SecretDecryptError(CryptoError):
    pass


def _b64url_decode(value: str) -> bytes:
    value = value.strip()
    padded = value + "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise MasterKeyError("master_key_invalid", "master key is not valid base64url") from exc


@dataclass(frozen=True)
class MasterKey:
    """The key-encryption key. ``repr`` never shows the key bytes."""

    raw: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.raw) != KEY_BYTES:
            raise MasterKeyError("master_key_invalid", f"master key must be exactly {KEY_BYTES} bytes")

    @classmethod
    def generate(cls) -> MasterKey:
        return cls(os.urandom(KEY_BYTES))

    @classmethod
    def from_b64(cls, value: str) -> MasterKey:
        return cls(_b64url_decode(value))

    def to_b64(self) -> str:
        return base64.urlsafe_b64encode(self.raw).decode("ascii").rstrip("=")

    @property
    def kek_id(self) -> str:
        return hmac.new(self.raw, b"keyladder:kek-id:v1", hashlib.sha256).hexdigest()[:16]

    def derive(self, label: str, length: int = 32, *, salt: bytes | None = None) -> bytes:
        """Derive an independent sub-key (HKDF-SHA256) for a named purpose (``salt``: optional, e.g. a
        random per-file value so every backup archive gets its own key)."""
        hkdf = HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=f"keyladder:{label}".encode())
        return hkdf.derive(self.raw)


@dataclass(frozen=True)
class EncryptedSecret:
    ciphertext: bytes
    nonce: bytes
    wrapped_dek: bytes
    dek_nonce: bytes
    kek_id: str


def secret_aad(credential_id: str, provider_slug: str, version: int) -> bytes:
    return f"keyladder:secret:v1|{credential_id}|{provider_slug}|{version}".encode()


def _dek_aad(kek_id: str, credential_id: str, version: int) -> bytes:
    return f"keyladder:dek:v1|{kek_id}|{credential_id}|{version}".encode()


def _wrap_dek(master: MasterKey, dek: bytes, credential_id: str, version: int) -> tuple[bytes, bytes]:
    nonce = os.urandom(NONCE_BYTES)
    wrapped = AESGCM(master.raw).encrypt(nonce, dek, _dek_aad(master.kek_id, credential_id, version))
    return wrapped, nonce


def _unwrap_dek(master: MasterKey, enc: EncryptedSecret, credential_id: str, version: int) -> bytes:
    if enc.kek_id != master.kek_id:
        raise SecretDecryptError(
            f"secret was wrapped with master key id {enc.kek_id}, but the loaded key is {master.kek_id}"
        )
    try:
        return AESGCM(master.raw).decrypt(
            enc.dek_nonce, enc.wrapped_dek, _dek_aad(enc.kek_id, credential_id, version)
        )
    except InvalidTag as exc:
        raise SecretDecryptError(
            "data key could not be unwrapped (wrong master key or tampered row)"
        ) from exc


def encrypt_secret(
    master: MasterKey, plaintext: str, *, credential_id: str, provider_slug: str, version: int
) -> EncryptedSecret:
    dek = os.urandom(KEY_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(dek).encrypt(
        nonce, plaintext.encode("utf-8"), secret_aad(credential_id, provider_slug, version)
    )
    wrapped, dek_nonce = _wrap_dek(master, dek, credential_id, version)
    return EncryptedSecret(ciphertext, nonce, wrapped, dek_nonce, master.kek_id)


def decrypt_secret(
    master: MasterKey, enc: EncryptedSecret, *, credential_id: str, provider_slug: str, version: int
) -> str:
    dek = _unwrap_dek(master, enc, credential_id, version)
    try:
        plaintext = AESGCM(dek).decrypt(
            enc.nonce, enc.ciphertext, secret_aad(credential_id, provider_slug, version)
        )
    except InvalidTag as exc:
        raise SecretDecryptError("secret could not be decrypted (tampered row or wrong binding)") from exc
    return plaintext.decode("utf-8")


def rewrap_secret(
    old: MasterKey, new: MasterKey, enc: EncryptedSecret, *, credential_id: str, version: int
) -> EncryptedSecret:
    """Re-wrap the data key under ``new`` without touching the secret ciphertext."""
    dek = _unwrap_dek(old, enc, credential_id, version)
    wrapped, dek_nonce = _wrap_dek(new, dek, credential_id, version)
    return EncryptedSecret(enc.ciphertext, enc.nonce, wrapped, dek_nonce, new.kek_id)


def make_canary(master: MasterKey) -> tuple[bytes, bytes]:
    nonce = os.urandom(NONCE_BYTES)
    return AESGCM(master.raw).encrypt(nonce, CANARY_PLAINTEXT, _CANARY_AAD), nonce


def verify_canary(master: MasterKey, ciphertext: bytes, nonce: bytes) -> bool:
    try:
        return AESGCM(master.raw).decrypt(nonce, ciphertext, _CANARY_AAD) == CANARY_PLAINTEXT
    except InvalidTag:
        return False


def secret_fingerprint(master: MasterKey, secret: str) -> str:
    """Short, non-reversible identifier of a secret (keyed by a master-key-derived sub-key).

    Used to detect "same secret?" (env import, apply) without decrypting. Changes on master-key rotation.
    """
    key = master.derive("fingerprint")
    return hmac.new(key, secret.encode("utf-8"), hashlib.sha256).hexdigest()[:12]


def secret_hint(secret: str) -> str:
    """The last four characters, only for secrets long enough that this reveals little."""
    return secret[-4:] if len(secret) >= 16 else ""


class IdentifierHasher:
    """Keyed hashing of identifiers (IP addresses, user agents) for audit/session rows."""

    def __init__(self, key: bytes) -> None:
        self._key = key

    @classmethod
    def from_master(cls, master: MasterKey) -> IdentifierHasher:
        return cls(master.derive("identifier-hash"))

    def hash(self, value: str | None) -> str | None:
        if not value:
            return None
        return hmac.new(self._key, value.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
