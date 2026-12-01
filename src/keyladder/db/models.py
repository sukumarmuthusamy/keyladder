"""SQLAlchemy models. See ``docs/data-model.md`` for the meaning of every table.

Conventions:

* primary keys are ULID strings (26 chars) unless noted; request ids are ``req_<ULID>``;
* every timestamp is an aware UTC datetime (:class:`~keyladder.db.types.UTCDateTime`);
* every ``model_id`` column except ``models.model_id`` refers to ``models.id`` (the internal row id);
  ``models.model_id`` is the provider's upstream model identifier;
* the ledger (``usage_entries``) and traces (``requests``/``request_attempts``) reference config objects by
  id **without** foreign keys so that history survives deletion of projects, keys or credentials.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    false,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from keyladder.db.types import JSONType, UTCDateTime

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

ID = String(26)
REQ_ID = String(64)
SLUG = String(64)
DIGEST = String(64)

SCOPE_TYPES = ("gateway", "project", "key", "provider", "credential", "pool", "model")
METRICS = ("requests", "input_tokens", "output_tokens", "total_tokens", "cost_micro_usd", "concurrent")
WINDOW_KINDS = ("minute", "hour", "day", "month", "rolling", "none")
LEDGER_KINDS = ("attempt", "adjustment")
LEDGER_STATES = ("reserved", "settled", "released", "uncertain")
USAGE_CONFIDENCE = ("observed", "estimated", "unknown")
MODEL_LIFECYCLE = ("active", "deprecated", "retired")
MODEL_ORIGINS = ("catalog", "discovered", "manual")
BREAKER_STATES = ("closed", "open", "half_open")
HEALTH_STATES = ("unknown", "healthy", "degraded", "quarantined")
CREDENTIAL_BILLING = ("free", "paid", "unknown")


def _in(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({quoted})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {datetime: UTCDateTime(), dict[str, Any]: JSONType, list[Any]: JSONType}


# --------------------------------------------------------------------------- owner & sessions


class Owner(Base):
    __tablename__ = "owners"

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    password_changed_at: Mapped[datetime]
    last_login_at: Mapped[datetime | None]


class OwnerSession(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    token_digest: Mapped[str] = mapped_column(DIGEST, unique=True)
    csrf_token_digest: Mapped[str] = mapped_column(DIGEST)
    owner_id: Mapped[str] = mapped_column(ForeignKey("owners.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime]
    last_seen_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    user_agent_hash: Mapped[str | None] = mapped_column(DIGEST)
    source_ip_hash: Mapped[str | None] = mapped_column(DIGEST)


class SetupToken(Base):
    """One-time tokens that allow creating (``initial``) or resetting (``reset``) the owner."""

    __tablename__ = "setup_tokens"
    __table_args__ = (CheckConstraint(_in("purpose", ("initial", "reset")), name="purpose"),)

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    token_digest: Mapped[str] = mapped_column(DIGEST, unique=True)
    purpose: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]
    invalidated_at: Mapped[datetime | None]


class MasterKeyState(Base):
    """Single row (id=1): the current key-encryption-key id plus an encrypted canary used to verify
    that the loaded master key is the one the database was encrypted with."""

    __tablename__ = "master_key_state"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    kek_id: Mapped[str] = mapped_column(String(32))
    canary_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    canary_nonce: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime]
    rotated_at: Mapped[datetime | None]


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index(None, "resource_type", "resource_id"),
        Index(None, "action", "ts"),
    )

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    ts: Mapped[datetime] = mapped_column(index=True)
    actor: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64))
    resource_type: Mapped[str] = mapped_column(String(64))
    resource_id: Mapped[str | None] = mapped_column(String(128))
    request_id: Mapped[str | None] = mapped_column(REQ_ID)
    source_ip_hash: Mapped[str | None] = mapped_column(DIGEST)
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)


# --------------------------------------------------------------------------- configuration


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    slug: Mapped[str] = mapped_column(SLUG, unique=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(Text, default="")
    default_route: Mapped[str | None] = mapped_column(String(128))
    allowed_routes: Mapped[list[Any] | None] = mapped_column(comment="NULL = all routes allowed")
    may_use_reserve: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class ProviderConfig(Base):
    __tablename__ = "provider_configs"

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    provider_slug: Mapped[str] = mapped_column(SLUG, unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    is_custom: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    base_url: Mapped[str | None] = mapped_column(String(2048), comment="only for custom profiles")
    display_name: Mapped[str | None] = mapped_column(String(128))
    is_local: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class QuotaPool(Base):
    __tablename__ = "quota_pools"

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    provider_slug: Mapped[str] = mapped_column(SLUG)
    description: Mapped[str] = mapped_column(Text, default="")
    #: quota exhaustion reported for one credential of the pool cools the whole pool down until then.
    cooldown_until: Mapped[datetime | None]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class Credential(Base):
    __tablename__ = "credentials"
    __table_args__ = (
        UniqueConstraint("provider_slug", "name"),
        Index(None, "provider_slug", "priority"),
        CheckConstraint("max_concurrency IS NULL OR max_concurrency > 0", name="max_concurrency_positive"),
        CheckConstraint("secret_version >= 1", name="secret_version_positive"),
        CheckConstraint(_in("health_state", HEALTH_STATES), name="health_state"),
        CheckConstraint(_in("billing", CREDENTIAL_BILLING), name="billing"),
    )

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    provider_slug: Mapped[str] = mapped_column(SLUG)
    name: Mapped[str] = mapped_column(String(128))
    priority: Mapped[int] = mapped_column(Integer, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    pool_id: Mapped[str | None] = mapped_column(ForeignKey("quota_pools.id", ondelete="SET NULL"), index=True)
    allowed_project_ids: Mapped[list[Any] | None] = mapped_column(comment="NULL = every project")
    paid_allowed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    #: how the provider bills this key: ``free`` tier, ``paid`` (billing enabled) or ``unknown``.
    billing: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    max_concurrency: Mapped[int | None] = mapped_column(Integer)
    cooldown_until: Mapped[datetime | None]
    health_state: Mapped[str] = mapped_column(String(16), default="unknown")
    last_error_class: Mapped[str | None] = mapped_column(String(64))
    last_validated_at: Mapped[datetime | None]
    last_validation_result: Mapped[str | None] = mapped_column(String(32))
    last_validation_detail: Mapped[str | None] = mapped_column(String(500))
    last_used_at: Mapped[datetime | None]
    expires_at: Mapped[datetime | None]
    rotation_note: Mapped[str | None] = mapped_column(Text)
    secret_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    secret_nonce: Mapped[bytes] = mapped_column(LargeBinary)
    wrapped_dek: Mapped[bytes] = mapped_column(LargeBinary)
    dek_nonce: Mapped[bytes] = mapped_column(LargeBinary)
    kek_id: Mapped[str] = mapped_column(String(32))
    secret_version: Mapped[int] = mapped_column(Integer, default=1)
    secret_fingerprint: Mapped[str] = mapped_column(String(16))
    secret_hint: Mapped[str] = mapped_column(String(8), default="")
    secret_updated_at: Mapped[datetime]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class ModelEntry(Base):
    __tablename__ = "models"
    __table_args__ = (
        UniqueConstraint("provider_slug", "model_id"),
        CheckConstraint(_in("lifecycle", MODEL_LIFECYCLE), name="lifecycle"),
        CheckConstraint(_in("origin", MODEL_ORIGINS), name="origin"),
    )

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    provider_slug: Mapped[str] = mapped_column(SLUG)
    model_id: Mapped[str] = mapped_column(String(256), comment="upstream model identifier")
    display_name: Mapped[str | None] = mapped_column(String(256))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    context_window: Mapped[int | None] = mapped_column(Integer)
    max_output_tokens: Mapped[int | None] = mapped_column(Integer)
    capabilities: Mapped[dict[str, Any]] = mapped_column(default=dict)
    pricing: Mapped[dict[str, Any] | None]
    free_tier: Mapped[bool | None] = mapped_column(Boolean)
    lifecycle: Mapped[str] = mapped_column(String(16), default="active")
    quality_tier: Mapped[int | None] = mapped_column(Integer)
    origin: Mapped[str] = mapped_column(String(16), default="manual")
    catalog_version: Mapped[str | None] = mapped_column(String(64))
    overrides: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class CredentialModel(Base):
    """Which models a credential may serve, and in which order (``rank`` ascending)."""

    __tablename__ = "credential_models"

    credential_id: Mapped[str] = mapped_column(
        ForeignKey("credentials.id", ondelete="CASCADE"), primary_key=True
    )
    model_id: Mapped[str] = mapped_column(
        ForeignKey("models.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    rank: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class Route(Base):
    __tablename__ = "routes"

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, comment="alias clients send as `model`")
    description: Mapped[str] = mapped_column(Text, default="")
    current_version_id: Mapped[str | None] = mapped_column(
        ID, comment="route_versions.id (application-enforced; no FK because of the cycle)"
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    #: unpublished work in progress (never routed; see ADR 0010). Saving it does not bump the config version.
    draft_config: Mapped[dict[str, Any] | None] = mapped_column(comment="NULL = no draft")
    draft_comment: Mapped[str | None] = mapped_column(Text)
    draft_updated_at: Mapped[datetime | None]
    #: the published version the draft was started from (shows a stale draft after a rollback or apply)
    draft_base_version: Mapped[int | None] = mapped_column(Integer)


class RouteVersion(Base):
    __tablename__ = "route_versions"
    __table_args__ = (UniqueConstraint("route_id", "version"),)

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    route_id: Mapped[str] = mapped_column(ForeignKey("routes.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    config: Mapped[dict[str, Any]]
    comment: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime]


class RouteCounter(Base):
    __tablename__ = "route_counters"

    route_id: Mapped[str] = mapped_column(ForeignKey("routes.id", ondelete="CASCADE"), primary_key=True)
    counter: Mapped[int] = mapped_column(BigInteger, default=0)


class VirtualKey(Base):
    __tablename__ = "virtual_keys"

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(16), unique=True)
    token_digest: Mapped[str] = mapped_column(DIGEST, unique=True)
    previous_token_digest: Mapped[str | None] = mapped_column(DIGEST)
    previous_valid_until: Mapped[datetime | None]
    name: Mapped[str] = mapped_column(String(128))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    allowed_routes: Mapped[list[Any] | None] = mapped_column(comment="NULL = inherit project")
    allowed_models: Mapped[list[Any] | None] = mapped_column(comment="NULL = no extra restriction")
    allowed_endpoints: Mapped[list[Any] | None] = mapped_column(
        comment="chat, messages, embeddings, models; NULL = all"
    )
    max_cost_micro_usd: Mapped[int | None] = mapped_column(
        BigInteger, comment="per-request cost ceiling; NULL = none"
    )
    may_use_reserve: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    expires_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]
    last_used_at: Mapped[datetime | None]
    rotated_at: Mapped[datetime | None]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class Limit(Base):
    __tablename__ = "limits"
    __table_args__ = (
        CheckConstraint("cap >= 0", name="cap_nonnegative"),
        CheckConstraint("reserve >= 0 AND reserve <= cap", name="reserve_within_cap"),
        CheckConstraint(_in("scope_type", SCOPE_TYPES), name="scope_type"),
        CheckConstraint(_in("metric", METRICS), name="metric"),
        CheckConstraint(_in("window_kind", WINDOW_KINDS), name="window_kind"),
        CheckConstraint(_in("source", ("user", "provider")), name="source"),
        Index(None, "scope_type", "scope_id"),
    )

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    scope_type: Mapped[str] = mapped_column(String(16))
    scope_id: Mapped[str | None] = mapped_column(String(128))
    metric: Mapped[str] = mapped_column(String(32))
    window_kind: Mapped[str] = mapped_column(String(16))
    window_seconds: Mapped[int | None] = mapped_column(Integer)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    reset_offset_minutes: Mapped[int] = mapped_column(Integer, default=0)
    cap: Mapped[int] = mapped_column(BigInteger)
    reserve: Mapped[int] = mapped_column(BigInteger, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    source: Mapped[str] = mapped_column(String(16), default="user")
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


# --------------------------------------------------------------------------- ledger & traces


#: Per-row ledger amount bounds (migration 0003; mirrored by keyladder.quota.admission.MAX_*_PER_ROW).
LEDGER_MAX_TOKENS = 2**31 - 1
LEDGER_MAX_COST_MICRO = 10**12
LEDGER_MAX_REQUESTS = 1_000_000
_LEDGER_AMOUNTS_CHECK = " AND ".join(
    f"{col} >= 0 AND {col} <= {bound}"
    for col, bound in (
        ("reserved_requests", LEDGER_MAX_REQUESTS),
        ("settled_requests", LEDGER_MAX_REQUESTS),
        ("reserved_input_tokens", LEDGER_MAX_TOKENS),
        ("settled_input_tokens", LEDGER_MAX_TOKENS),
        ("reserved_output_tokens", LEDGER_MAX_TOKENS),
        ("settled_output_tokens", LEDGER_MAX_TOKENS),
        ("reserved_cost_micro", LEDGER_MAX_COST_MICRO),
        ("settled_cost_micro", LEDGER_MAX_COST_MICRO),
    )
)


class UsageEntry(Base):
    """THE usage ledger: one row per upstream attempt or manual adjustment."""

    __tablename__ = "usage_entries"
    __table_args__ = (
        CheckConstraint(_in("kind", LEDGER_KINDS), name="kind"),
        CheckConstraint(_in("state", LEDGER_STATES), name="state"),
        CheckConstraint(_in("usage_confidence", USAGE_CONFIDENCE), name="usage_confidence"),
        CheckConstraint(_LEDGER_AMOUNTS_CHECK, name="amounts_bounded"),
        Index(None, "project_id", "created_at"),
        Index(None, "key_id", "created_at"),
        Index(None, "provider_slug", "created_at"),
        Index(None, "credential_id", "created_at"),
        Index(None, "pool_id", "created_at"),
        Index(None, "model_id", "created_at"),
        Index(None, "state", "lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    request_id: Mapped[str | None] = mapped_column(REQ_ID, index=True)
    attempt_no: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(16), default="attempt")
    state: Mapped[str] = mapped_column(String(16), default="reserved")
    created_at: Mapped[datetime] = mapped_column(index=True)
    dispatched_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    lease_expires_at: Mapped[datetime | None]
    project_id: Mapped[str | None] = mapped_column(ID)
    key_id: Mapped[str | None] = mapped_column(ID)
    provider_slug: Mapped[str | None] = mapped_column(SLUG)
    credential_id: Mapped[str | None] = mapped_column(ID)
    pool_id: Mapped[str | None] = mapped_column(ID)
    model_id: Mapped[str | None] = mapped_column(ID)
    uses_reserve: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    reserved_requests: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved_output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved_cost_micro: Mapped[int] = mapped_column(BigInteger, default=0)
    settled_requests: Mapped[int] = mapped_column(BigInteger, default=0)
    settled_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    settled_output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    settled_cost_micro: Mapped[int] = mapped_column(BigInteger, default=0)
    usage_confidence: Mapped[str] = mapped_column(String(16), default="unknown")
    note: Mapped[str | None] = mapped_column(Text)


class RequestTrace(Base):
    """Trace header for one client request (``requests`` table)."""

    __tablename__ = "requests"
    __table_args__ = (
        Index(None, "project_id", "created_at"),
        Index(None, "status", "created_at"),
        Index(None, "provider_slug", "created_at"),
        Index(None, "model_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(REQ_ID, primary_key=True)
    client_request_id: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(index=True)
    finished_at: Mapped[datetime | None]
    project_id: Mapped[str | None] = mapped_column(ID)
    key_id: Mapped[str | None] = mapped_column(ID)
    endpoint: Mapped[str] = mapped_column(String(64))
    requested_model: Mapped[str | None] = mapped_column(String(256))
    route_name: Mapped[str | None] = mapped_column(String(128))
    route_version: Mapped[int | None] = mapped_column(Integer)
    strategy: Mapped[str | None] = mapped_column(String(32))
    stream: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    requirements: Mapped[dict[str, Any] | None]
    decision: Mapped[dict[str, Any] | None]
    status: Mapped[str] = mapped_column(String(16), default="pending")
    http_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(64))
    provider_slug: Mapped[str | None] = mapped_column(SLUG)
    model_id: Mapped[str | None] = mapped_column(ID)
    credential_id: Mapped[str | None] = mapped_column(ID)
    attempts_count: Mapped[int] = mapped_column(Integer, default=0)
    first_byte_ms: Mapped[int | None] = mapped_column(Integer)
    total_ms: Mapped[int | None] = mapped_column(Integer)
    #: time spent in upstream calls (sum of the dispatched attempts' ``latency_ms``); NULL if none dispatched
    upstream_ms: Mapped[int | None] = mapped_column(Integer)
    #: gateway overhead: ``total_ms - upstream_ms`` (all of ``total_ms`` when nothing was dispatched)
    overhead_ms: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cost_micro: Mapped[int | None] = mapped_column(BigInteger)
    cost_confidence: Mapped[str | None] = mapped_column(String(16))
    retention_until: Mapped[datetime | None] = mapped_column(index=True)


class RequestAttempt(Base):
    __tablename__ = "request_attempts"
    __table_args__ = (UniqueConstraint("request_id", "ordinal"),)

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"))
    ordinal: Mapped[int] = mapped_column(Integer)
    provider_slug: Mapped[str | None] = mapped_column(SLUG)
    model_id: Mapped[str | None] = mapped_column(ID)
    credential_id: Mapped[str | None] = mapped_column(ID)
    started_at: Mapped[datetime]
    ended_at: Mapped[datetime | None]
    outcome: Mapped[str] = mapped_column(String(32))
    error_class: Mapped[str | None] = mapped_column(String(64))
    http_status: Mapped[int | None] = mapped_column(Integer)
    #: upstream time of this attempt (dispatch to response or failure)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    #: gateway time spent on this attempt before dispatch (admission, egress check, decrypt, request build)
    overhead_ms: Mapped[int | None] = mapped_column(Integer)
    retry_after_s: Mapped[float | None] = mapped_column(Float)
    committed_stream: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)


class TraceContent(Base):
    """Opt-in captured content for one trace (``content_capture``): the request messages and the response
    text, scrubbed of known secrets before storage, with a short expiry of its own (``expires_at``, default
    24 h). Never part of backups, exports or the config export. Deleted with its trace."""

    __tablename__ = "trace_contents"

    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime]
    expires_at: Mapped[datetime] = mapped_column(index=True)
    request_messages: Mapped[list[Any] | None]
    response_text: Mapped[str | None] = mapped_column(Text)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class DeploymentHealth(Base):
    __tablename__ = "deployment_health"
    __table_args__ = (
        UniqueConstraint("provider_slug", "credential_id", "model_id"),
        CheckConstraint(_in("state", BREAKER_STATES), name="state"),
    )

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    provider_slug: Mapped[str] = mapped_column(SLUG)
    credential_id: Mapped[str] = mapped_column(ForeignKey("credentials.id", ondelete="CASCADE"), index=True)
    model_id: Mapped[str] = mapped_column(ForeignKey("models.id", ondelete="CASCADE"), index=True)
    state: Mapped[str] = mapped_column(String(16), default="closed")
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    opened_until: Mapped[datetime | None]
    cooldown_until: Mapped[datetime | None]
    last_success_at: Mapped[datetime | None]
    last_failure_at: Mapped[datetime | None]
    last_error_class: Mapped[str | None] = mapped_column(String(64))
    ewma_latency_ms: Mapped[float | None] = mapped_column(Float)
    success_count: Mapped[int] = mapped_column(BigInteger, default=0)
    failure_count: Mapped[int] = mapped_column(BigInteger, default=0)
    #: provider-reported rate-limit snapshot (advisory, never used for admission)
    provider_ratelimit: Mapped[dict[str, Any] | None]
    trip_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    disabled_reason: Mapped[str | None] = mapped_column(String(64))
    probe_started_at: Mapped[datetime | None]
    updated_at: Mapped[datetime]


class ConfigState(Base):
    """Single row (id=1): ``version`` is bumped in the same transaction as every routing-relevant write
    (see ``keyladder.db.config_version``); request paths compare it to their cached snapshot."""

    __tablename__ = "config_state"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    version: Mapped[int] = mapped_column(BigInteger)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONType)
    updated_at: Mapped[datetime]


class EvalRun(Base):
    __tablename__ = "eval_runs"

    id: Mapped[str] = mapped_column(ID, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(index=True)
    finished_at: Mapped[datetime | None]
    status: Mapped[str] = mapped_column(String(16), default="pending")
    suite_version: Mapped[str] = mapped_column(String(64))
    config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    summary: Mapped[dict[str, Any] | None]
    report: Mapped[dict[str, Any] | None]


__all__ = [
    "METRICS",
    "SCOPE_TYPES",
    "WINDOW_KINDS",
    "AppSetting",
    "AuditEvent",
    "Base",
    "ConfigState",
    "Credential",
    "CredentialModel",
    "DeploymentHealth",
    "EvalRun",
    "Limit",
    "MasterKeyState",
    "ModelEntry",
    "Owner",
    "OwnerSession",
    "Project",
    "ProviderConfig",
    "QuotaPool",
    "RequestAttempt",
    "RequestTrace",
    "Route",
    "RouteCounter",
    "RouteVersion",
    "SetupToken",
    "UsageEntry",
    "VirtualKey",
]
