"""Credential storage: encryption on write, decryption for the data plane, bulk/env import parsing."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.clock import Clock
from keyladder.db.models import Credential
from keyladder.ids import new_ulid
from keyladder.security.crypto import (
    EncryptedSecret,
    MasterKey,
    decrypt_secret,
    encrypt_secret,
    secret_fingerprint,
    secret_hint,
)
from keyladder.security.redaction import redact_secrets

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_SECRET_LENGTH = 8192


class SecretFormatError(ValueError):
    pass


def validate_secret(secret: str) -> str:
    cleaned = secret.strip()
    if not cleaned:
        raise SecretFormatError("secret must not be empty")
    if len(cleaned) > MAX_SECRET_LENGTH:
        raise SecretFormatError("secret is too long")
    if any(ch in cleaned for ch in "\r\n\x00"):
        raise SecretFormatError("secret must be a single line")
    return cleaned


def _encrypted(row: Credential) -> EncryptedSecret:
    return EncryptedSecret(
        row.secret_ciphertext, row.secret_nonce, row.wrapped_dek, row.dek_nonce, row.kek_id
    )


def _apply(row: Credential, enc: EncryptedSecret) -> None:
    row.secret_ciphertext = enc.ciphertext
    row.secret_nonce = enc.nonce
    row.wrapped_dek = enc.wrapped_dek
    row.dek_nonce = enc.dek_nonce
    row.kek_id = enc.kek_id


def decrypt_credential_secret(master: MasterKey, row: Credential) -> str:
    """Plaintext secret for a credential row. Raises SecretDecryptError on any mismatch/tamper."""
    return decrypt_secret(
        master,
        _encrypted(row),
        credential_id=row.id,
        provider_slug=row.provider_slug,
        version=row.secret_version,
    )


def new_credential(
    master: MasterKey,
    *,
    provider_slug: str,
    name: str,
    secret: str,
    clock: Clock,
    attrs: dict[str, Any] | None = None,
) -> Credential:
    secret = validate_secret(secret)
    now = clock.now()
    row = Credential(
        id=new_ulid(clock),
        provider_slug=provider_slug,
        name=name,
        secret_version=1,
        secret_fingerprint=secret_fingerprint(master, secret),
        secret_hint=secret_hint(secret),
        secret_updated_at=now,
        created_at=now,
        updated_at=now,
        health_state="unknown",
        **(attrs or {}),
    )
    _apply(row, encrypt_secret(master, secret, credential_id=row.id, provider_slug=provider_slug, version=1))
    return row


def replace_secret(master: MasterKey, row: Credential, secret: str, *, clock: Clock) -> None:
    """Rotate the stored secret (new DEK, version + 1) and reset validation/health state."""
    secret = validate_secret(secret)
    version = row.secret_version + 1
    _apply(
        row,
        encrypt_secret(
            master, secret, credential_id=row.id, provider_slug=row.provider_slug, version=version
        ),
    )
    now = clock.now()
    row.secret_version = version
    row.secret_fingerprint = secret_fingerprint(master, secret)
    row.secret_hint = secret_hint(secret)
    row.secret_updated_at = now
    row.updated_at = now
    row.last_validated_at = None
    row.last_validation_result = None
    row.last_validation_detail = None
    row.health_state = "unknown"
    row.last_error_class = None
    row.cooldown_until = None


async def add_credential(db: AsyncSession, row: Credential) -> Credential:
    db.add(row)
    await db.flush()
    return row


# --------------------------------------------------------------------------- bulk import


@dataclass(frozen=True)
class BulkLine:
    line_no: int
    provider_slug: str | None
    name: str | None
    secret: str | None = field(repr=False)
    error: str | None


_BULK_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9_-]{0,62})[ \t]*:[ \t]*([A-Za-z0-9][A-Za-z0-9._-]{0,63})[ \t]*=(.*)$"
)
MIN_BULK_SECRET_LENGTH = 8
_FORMAT_HINT = "expected PROVIDER:NAME=secret"


def looks_like_secret(value: str) -> bool:
    """Heuristic: does ``value`` (meant as a *name*) look like an API key? Known key shapes, or long,
    high-entropy tokens mixing letters and digits."""
    if redact_secrets(value) != value:
        return True
    if len(value) < 24:
        return False
    if not (any(c.isdigit() for c in value) and any(c.isalpha() for c in value)):
        return False
    counts = {c: value.count(c) for c in set(value)}
    entropy = -sum((n / len(value)) * math.log2(n / len(value)) for n in counts.values())
    return entropy >= 3.5


def parse_bulk_text(text: str) -> list[BulkLine]:
    """Parse ``PROVIDER:NAME=secret`` lines; blank lines and ``#`` comments are skipped.

    The parse is strict so a secret can never be mistaken for a name: names are at most 64 characters and
    must not look like a key, and secrets must be at least 8 characters (not just ``=`` padding). Invalid
    lines report only the line number and a reason: neither the provider, the name nor the secret part of
    the line is echoed."""
    out: list[BulkLine] = []
    for index, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        match = _BULK_RE.match(stripped)
        if match is None:
            out.append(BulkLine(index, None, None, None, _FORMAT_HINT))
            continue
        provider, name, secret = match.group(1).lower(), match.group(2), match.group(3).strip()
        if looks_like_secret(name):
            out.append(BulkLine(index, None, None, None, f"the name looks like a secret; {_FORMAT_HINT}"))
            continue
        if len(secret) >= 2 and secret[0] == secret[-1] and secret[0] in "'\"":
            secret = secret[1:-1]
        if len(secret) < MIN_BULK_SECRET_LENGTH or not secret.strip("="):
            out.append(BulkLine(index, None, None, None, f"secret is missing or too short; {_FORMAT_HINT}"))
            continue
        try:
            secret = validate_secret(secret)
        except SecretFormatError as exc:
            out.append(BulkLine(index, None, None, None, str(exc)))
            continue
        out.append(BulkLine(index, provider, name, secret, None))
    return out


# --------------------------------------------------------------------------- credential testing


TestStatus = Literal["ok", "failed", "not_available"]


@dataclass(frozen=True)
class CredentialTestInput:
    credential_id: str
    provider_slug: str
    secret: str = field(repr=False)
    base_url: str | None
    model_id: str | None


@dataclass(frozen=True)
class CredentialTestResult:
    status: TestStatus
    detail: str
    error_class: str | None = None
    latency_ms: int | None = None
    checked_at: datetime | None = None


class CredentialTester(Protocol):
    """Validates a credential against its provider (the integration layer supplies a real one)."""

    async def test(self, request: CredentialTestInput) -> CredentialTestResult: ...


class UnavailableCredentialTester:
    async def test(self, request: CredentialTestInput) -> CredentialTestResult:
        return CredentialTestResult("not_available", "credential testing is not available in this build")
