"""Virtual (gateway) API keys.

Format: ``kl-<public id: 10 chars [0-9a-z]>-<secret: 43 chars base64url (32 random bytes)>`` — 57 chars.
Only the SHA-256 digest of the full token is stored. Verification looks the row up by public id and then
compares digests in constant time. Plaintext is returned exactly once (create or rotate).

Rotation keeps the public id, replaces the digest and, optionally, keeps the previous digest valid until
``previous_valid_until`` (grace period) so clients can be redeployed without downtime.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from keyladder.db.models import Project, VirtualKey

PREFIX = "kl-"
PUBLIC_ID_LENGTH = 10
SECRET_LENGTH = 43
TOKEN_LENGTH = len(PREFIX) + PUBLIC_ID_LENGTH + 1 + SECRET_LENGTH
_PUBLIC_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"
TOKEN_RE = re.compile(r"^kl-([0-9a-z]{10})-([A-Za-z0-9_-]{43})$")


@dataclass(frozen=True)
class GeneratedKey:
    token: str
    public_id: str
    digest: str


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_public_id() -> str:
    return "".join(secrets.choice(_PUBLIC_ALPHABET) for _ in range(PUBLIC_ID_LENGTH))


def generate_token(public_id: str | None = None) -> GeneratedKey:
    public_id = public_id or new_public_id()
    secret = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    token = f"{PREFIX}{public_id}-{secret}"
    return GeneratedKey(token=token, public_id=public_id, digest=token_digest(token))


def parse_public_id(token: str) -> str | None:
    match = TOKEN_RE.fullmatch(token)
    return match.group(1) if match else None


def masked(public_id: str) -> str:
    return f"{PREFIX}{public_id}-{'*' * 8}"


class KeyCheck(StrEnum):
    ok = "ok"
    malformed = "malformed"
    unknown = "unknown"
    revoked = "revoked"
    expired = "expired"
    project_disabled = "project_disabled"


@dataclass(frozen=True)
class KeyAuthResult:
    status: KeyCheck
    key: VirtualKey | None = None
    project: Project | None = None
    via_grace: bool = False


def digest_matches(row: VirtualKey, token: str, now: datetime) -> tuple[bool, bool]:
    """Return (matches, matched_previous_digest_within_grace)."""
    supplied = token_digest(token).encode("ascii")
    if hmac.compare_digest(supplied, row.token_digest.encode("ascii")):
        return True, False
    previous = row.previous_token_digest
    if (
        previous is not None
        and row.previous_valid_until is not None
        and now < row.previous_valid_until
        and hmac.compare_digest(supplied, previous.encode("ascii"))
    ):
        return True, True
    return False, False


async def authenticate_virtual_key(db: AsyncSession, token: str, now: datetime) -> KeyAuthResult:
    """Resolve a presented token to its key and project. Callers must present all non-ok results to
    the client with one generic message (do not reveal whether a key id exists)."""
    public_id = parse_public_id(token)
    if public_id is None:
        return KeyAuthResult(KeyCheck.malformed)
    # One round trip: the key and its project (outer join, so a missing project is still detected).
    found = (
        await db.execute(
            select(VirtualKey, Project)
            .outerjoin(Project, Project.id == VirtualKey.project_id)
            .where(VirtualKey.public_id == public_id)
        )
    ).one_or_none()
    row: VirtualKey | None = found[0] if found is not None else None
    if row is None or found is None:
        # Spend the same digest work to keep timing uniform.
        hmac.compare_digest(token_digest(token).encode("ascii"), b"0" * 64)
        return KeyAuthResult(KeyCheck.unknown)
    matches, via_grace = digest_matches(row, token, now)
    if not matches:
        return KeyAuthResult(KeyCheck.unknown)
    if row.revoked_at is not None and row.revoked_at <= now:
        return KeyAuthResult(KeyCheck.revoked, row)
    if row.expires_at is not None and row.expires_at <= now:
        return KeyAuthResult(KeyCheck.expired, row)
    project: Project | None = found[1]
    if project is None or not project.enabled:
        return KeyAuthResult(KeyCheck.project_disabled, row, project)
    return KeyAuthResult(KeyCheck.ok, row, project, via_grace)
