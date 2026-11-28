"""initial schema

Revision ID: 0001
Revises:
Create Date: 2026-11-26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# JSON on every backend, JSONB on PostgreSQL; Python None is stored as SQL NULL.
JSON_T = sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(none_as_null=True), "postgresql")


def upgrade() -> None:
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", JSON_T, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_app_settings")),
    )
    op.create_table(
        "audit_events",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=True),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("source_ip_hash", sa.String(length=64), nullable=True),
        sa.Column("details", JSON_T, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_events")),
    )
    with op.batch_alter_table("audit_events", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_audit_events_action_ts"), ["action", "ts"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_audit_events_resource_type_resource_id"),
            ["resource_type", "resource_id"],
            unique=False,
        )
        batch_op.create_index(batch_op.f("ix_audit_events_ts"), ["ts"], unique=False)

    op.create_table(
        "eval_runs",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("suite_version", sa.String(length=64), nullable=False),
        sa.Column("config", JSON_T, nullable=False),
        sa.Column("summary", JSON_T, nullable=True),
        sa.Column("report", JSON_T, nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_eval_runs")),
    )
    with op.batch_alter_table("eval_runs", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_eval_runs_created_at"), ["created_at"], unique=False)

    op.create_table(
        "limits",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("scope_type", sa.String(length=16), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=True),
        sa.Column("metric", sa.String(length=32), nullable=False),
        sa.Column("window_kind", sa.String(length=16), nullable=False),
        sa.Column("window_seconds", sa.Integer(), nullable=True),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("reset_offset_minutes", sa.Integer(), nullable=False),
        sa.Column("cap", sa.BigInteger(), nullable=False),
        sa.Column("reserve", sa.BigInteger(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "metric IN ('requests', 'input_tokens', 'output_tokens', 'total_tokens', 'cost_micro_usd', 'concurrent')",  # noqa: E501
            name=op.f("ck_limits_metric"),
        ),
        sa.CheckConstraint(
            "scope_type IN ('gateway', 'project', 'key', 'provider', 'credential', 'pool', 'model')",
            name=op.f("ck_limits_scope_type"),
        ),
        sa.CheckConstraint("source IN ('user', 'provider')", name=op.f("ck_limits_source")),
        sa.CheckConstraint(
            "window_kind IN ('minute', 'hour', 'day', 'month', 'rolling', 'none')",
            name=op.f("ck_limits_window_kind"),
        ),
        sa.CheckConstraint("cap >= 0", name=op.f("ck_limits_cap_nonnegative")),
        sa.CheckConstraint("reserve >= 0 AND reserve <= cap", name=op.f("ck_limits_reserve_within_cap")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_limits")),
        sa.UniqueConstraint("name", name=op.f("uq_limits_name")),
    )
    with op.batch_alter_table("limits", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_limits_scope_type_scope_id"), ["scope_type", "scope_id"], unique=False
        )

    op.create_table(
        "master_key_state",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("kek_id", sa.String(length=32), nullable=False),
        sa.Column("canary_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("canary_nonce", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id = 1", name=op.f("ck_master_key_state_singleton")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_master_key_state")),
    )
    op.create_table(
        "models",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("provider_slug", sa.String(length=64), nullable=False),
        sa.Column("model_id", sa.String(length=256), nullable=False, comment="upstream model identifier"),
        sa.Column("display_name", sa.String(length=256), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("context_window", sa.Integer(), nullable=True),
        sa.Column("max_output_tokens", sa.Integer(), nullable=True),
        sa.Column("capabilities", JSON_T, nullable=False),
        sa.Column("pricing", JSON_T, nullable=True),
        sa.Column("free_tier", sa.Boolean(), nullable=True),
        sa.Column("lifecycle", sa.String(length=16), nullable=False),
        sa.Column("quality_tier", sa.Integer(), nullable=True),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("catalog_version", sa.String(length=64), nullable=True),
        sa.Column("overrides", JSON_T, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "lifecycle IN ('active', 'deprecated', 'retired')", name=op.f("ck_models_lifecycle")
        ),
        sa.CheckConstraint("origin IN ('catalog', 'discovered', 'manual')", name=op.f("ck_models_origin")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_models")),
        sa.UniqueConstraint("provider_slug", "model_id", name=op.f("uq_models_provider_slug_model_id")),
    )
    op.create_table(
        "owners",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_owners")),
        sa.UniqueConstraint("username", name=op.f("uq_owners_username")),
    )
    op.create_table(
        "projects",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("default_route", sa.String(length=128), nullable=True),
        sa.Column("allowed_routes", JSON_T, nullable=True, comment="NULL = all routes allowed"),
        sa.Column("may_use_reserve", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_projects")),
        sa.UniqueConstraint("slug", name=op.f("uq_projects_slug")),
    )
    op.create_table(
        "provider_configs",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("provider_slug", sa.String(length=64), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("is_custom", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("base_url", sa.String(length=2048), nullable=True, comment="only for custom profiles"),
        sa.Column("display_name", sa.String(length=128), nullable=True),
        sa.Column("is_local", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("settings", JSON_T, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_provider_configs")),
        sa.UniqueConstraint("provider_slug", name=op.f("uq_provider_configs_provider_slug")),
    )
    op.create_table(
        "quota_pools",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("provider_slug", sa.String(length=64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_quota_pools")),
        sa.UniqueConstraint("name", name=op.f("uq_quota_pools_name")),
    )
    op.create_table(
        "requests",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("client_request_id", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("project_id", sa.String(length=26), nullable=True),
        sa.Column("key_id", sa.String(length=26), nullable=True),
        sa.Column("endpoint", sa.String(length=64), nullable=False),
        sa.Column("requested_model", sa.String(length=256), nullable=True),
        sa.Column("route_name", sa.String(length=128), nullable=True),
        sa.Column("route_version", sa.Integer(), nullable=True),
        sa.Column("strategy", sa.String(length=32), nullable=True),
        sa.Column("stream", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("requirements", JSON_T, nullable=True),
        sa.Column("decision", JSON_T, nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("provider_slug", sa.String(length=64), nullable=True),
        sa.Column("model_id", sa.String(length=26), nullable=True),
        sa.Column("credential_id", sa.String(length=26), nullable=True),
        sa.Column("attempts_count", sa.Integer(), nullable=False),
        sa.Column("first_byte_ms", sa.Integer(), nullable=True),
        sa.Column("total_ms", sa.Integer(), nullable=True),
        sa.Column("input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("output_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cost_micro", sa.BigInteger(), nullable=True),
        sa.Column("cost_confidence", sa.String(length=16), nullable=True),
        sa.Column("retention_until", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_requests")),
    )
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_requests_created_at"), ["created_at"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_requests_model_id_created_at"), ["model_id", "created_at"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_requests_project_id_created_at"), ["project_id", "created_at"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_requests_provider_slug_created_at"), ["provider_slug", "created_at"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_requests_retention_until"), ["retention_until"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_requests_status_created_at"), ["status", "created_at"], unique=False
        )

    op.create_table(
        "routes",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False, comment="alias clients send as `model`"),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "current_version_id",
            sa.String(length=26),
            nullable=True,
            comment="route_versions.id (application-enforced; no FK because of the cycle)",
        ),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_routes")),
        sa.UniqueConstraint("name", name=op.f("uq_routes_name")),
    )
    op.create_table(
        "setup_tokens",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("purpose", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("purpose IN ('initial', 'reset')", name=op.f("ck_setup_tokens_purpose")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_setup_tokens")),
        sa.UniqueConstraint("token_digest", name=op.f("uq_setup_tokens_token_digest")),
    )
    op.create_table(
        "usage_entries",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("project_id", sa.String(length=26), nullable=True),
        sa.Column("key_id", sa.String(length=26), nullable=True),
        sa.Column("provider_slug", sa.String(length=64), nullable=True),
        sa.Column("credential_id", sa.String(length=26), nullable=True),
        sa.Column("pool_id", sa.String(length=26), nullable=True),
        sa.Column("model_id", sa.String(length=26), nullable=True),
        sa.Column("uses_reserve", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("reserved_requests", sa.BigInteger(), nullable=False),
        sa.Column("reserved_input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("reserved_output_tokens", sa.BigInteger(), nullable=False),
        sa.Column("reserved_cost_micro", sa.BigInteger(), nullable=False),
        sa.Column("settled_requests", sa.BigInteger(), nullable=False),
        sa.Column("settled_input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("settled_output_tokens", sa.BigInteger(), nullable=False),
        sa.Column("settled_cost_micro", sa.BigInteger(), nullable=False),
        sa.Column("usage_confidence", sa.String(length=16), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.CheckConstraint("kind IN ('attempt', 'adjustment')", name=op.f("ck_usage_entries_kind")),
        sa.CheckConstraint(
            "state IN ('reserved', 'settled', 'released', 'uncertain')", name=op.f("ck_usage_entries_state")
        ),
        sa.CheckConstraint(
            "usage_confidence IN ('observed', 'estimated', 'unknown')",
            name=op.f("ck_usage_entries_usage_confidence"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_usage_entries")),
    )
    with op.batch_alter_table("usage_entries", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_usage_entries_created_at"), ["created_at"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_usage_entries_credential_id_created_at"),
            ["credential_id", "created_at"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_usage_entries_key_id_created_at"), ["key_id", "created_at"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_usage_entries_model_id_created_at"), ["model_id", "created_at"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_usage_entries_pool_id_created_at"), ["pool_id", "created_at"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_usage_entries_project_id_created_at"), ["project_id", "created_at"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_usage_entries_provider_slug_created_at"),
            ["provider_slug", "created_at"],
            unique=False,
        )
        batch_op.create_index(batch_op.f("ix_usage_entries_request_id"), ["request_id"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_usage_entries_state_lease_expires_at"), ["state", "lease_expires_at"], unique=False
        )

    op.create_table(
        "credentials",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("provider_slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("pool_id", sa.String(length=26), nullable=True),
        sa.Column("allowed_project_ids", JSON_T, nullable=True, comment="NULL = every project"),
        sa.Column("paid_allowed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("max_concurrency", sa.Integer(), nullable=True),
        sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("health_state", sa.String(length=16), nullable=False),
        sa.Column("last_error_class", sa.String(length=64), nullable=True),
        sa.Column("last_validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_validation_result", sa.String(length=32), nullable=True),
        sa.Column("last_validation_detail", sa.String(length=500), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rotation_note", sa.Text(), nullable=True),
        sa.Column("secret_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("secret_nonce", sa.LargeBinary(), nullable=False),
        sa.Column("wrapped_dek", sa.LargeBinary(), nullable=False),
        sa.Column("dek_nonce", sa.LargeBinary(), nullable=False),
        sa.Column("kek_id", sa.String(length=32), nullable=False),
        sa.Column("secret_version", sa.Integer(), nullable=False),
        sa.Column("secret_fingerprint", sa.String(length=16), nullable=False),
        sa.Column("secret_hint", sa.String(length=8), nullable=False),
        sa.Column("secret_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "health_state IN ('unknown', 'healthy', 'degraded', 'quarantined')",
            name=op.f("ck_credentials_health_state"),
        ),
        sa.CheckConstraint(
            "max_concurrency IS NULL OR max_concurrency > 0",
            name=op.f("ck_credentials_max_concurrency_positive"),
        ),
        sa.CheckConstraint("secret_version >= 1", name=op.f("ck_credentials_secret_version_positive")),
        sa.ForeignKeyConstraint(
            ["pool_id"],
            ["quota_pools.id"],
            name=op.f("fk_credentials_pool_id_quota_pools"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_credentials")),
        sa.UniqueConstraint("provider_slug", "name", name=op.f("uq_credentials_provider_slug_name")),
    )
    with op.batch_alter_table("credentials", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_credentials_pool_id"), ["pool_id"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_credentials_provider_slug_priority"), ["provider_slug", "priority"], unique=False
        )

    op.create_table(
        "request_attempts",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("provider_slug", sa.String(length=64), nullable=True),
        sa.Column("model_id", sa.String(length=26), nullable=True),
        sa.Column("credential_id", sa.String(length=26), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column("error_class", sa.String(length=64), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("retry_after_s", sa.Float(), nullable=True),
        sa.Column("committed_stream", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("output_tokens", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["requests.id"],
            name=op.f("fk_request_attempts_request_id_requests"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_request_attempts")),
        sa.UniqueConstraint("request_id", "ordinal", name=op.f("uq_request_attempts_request_id_ordinal")),
    )
    op.create_table(
        "route_counters",
        sa.Column("route_id", sa.String(length=26), nullable=False),
        sa.Column("counter", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["route_id"], ["routes.id"], name=op.f("fk_route_counters_route_id_routes"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("route_id", name=op.f("pk_route_counters")),
    )
    op.create_table(
        "route_versions",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("route_id", sa.String(length=26), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("config", JSON_T, nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["route_id"], ["routes.id"], name=op.f("fk_route_versions_route_id_routes"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_route_versions")),
        sa.UniqueConstraint("route_id", "version", name=op.f("uq_route_versions_route_id_version")),
    )
    with op.batch_alter_table("route_versions", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_route_versions_route_id"), ["route_id"], unique=False)

    op.create_table(
        "sessions",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("csrf_token_digest", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=26), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("user_agent_hash", sa.String(length=64), nullable=True),
        sa.Column("source_ip_hash", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["owners.id"], name=op.f("fk_sessions_owner_id_owners"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sessions")),
        sa.UniqueConstraint("token_digest", name=op.f("uq_sessions_token_digest")),
    )
    with op.batch_alter_table("sessions", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_sessions_owner_id"), ["owner_id"], unique=False)

    op.create_table(
        "virtual_keys",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("public_id", sa.String(length=16), nullable=False),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("previous_token_digest", sa.String(length=64), nullable=True),
        sa.Column("previous_valid_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("project_id", sa.String(length=26), nullable=False),
        sa.Column("allowed_routes", JSON_T, nullable=True, comment="NULL = inherit project"),
        sa.Column("allowed_models", JSON_T, nullable=True, comment="NULL = no extra restriction"),
        sa.Column("may_use_reserve", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_virtual_keys_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_virtual_keys")),
        sa.UniqueConstraint("public_id", name=op.f("uq_virtual_keys_public_id")),
        sa.UniqueConstraint("token_digest", name=op.f("uq_virtual_keys_token_digest")),
    )
    with op.batch_alter_table("virtual_keys", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_virtual_keys_project_id"), ["project_id"], unique=False)

    op.create_table(
        "credential_models",
        sa.Column("credential_id", sa.String(length=26), nullable=False),
        sa.Column("model_id", sa.String(length=26), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["credentials.id"],
            name=op.f("fk_credential_models_credential_id_credentials"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["model_id"], ["models.id"], name=op.f("fk_credential_models_model_id_models"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("credential_id", "model_id", name=op.f("pk_credential_models")),
    )
    with op.batch_alter_table("credential_models", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_credential_models_model_id"), ["model_id"], unique=False)

    op.create_table(
        "deployment_health",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("provider_slug", sa.String(length=64), nullable=False),
        sa.Column("credential_id", sa.String(length=26), nullable=False),
        sa.Column("model_id", sa.String(length=26), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("opened_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_failure_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_class", sa.String(length=64), nullable=True),
        sa.Column("ewma_latency_ms", sa.Float(), nullable=True),
        sa.Column("success_count", sa.BigInteger(), nullable=False),
        sa.Column("failure_count", sa.BigInteger(), nullable=False),
        sa.Column("provider_ratelimit", JSON_T, nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('closed', 'open', 'half_open')", name=op.f("ck_deployment_health_state")
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["credentials.id"],
            name=op.f("fk_deployment_health_credential_id_credentials"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["model_id"], ["models.id"], name=op.f("fk_deployment_health_model_id_models"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deployment_health")),
        sa.UniqueConstraint(
            "provider_slug",
            "credential_id",
            "model_id",
            name=op.f("uq_deployment_health_provider_slug_credential_id_model_id"),
        ),
    )
    with op.batch_alter_table("deployment_health", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_deployment_health_credential_id"), ["credential_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_deployment_health_model_id"), ["model_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("deployment_health", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_deployment_health_model_id"))
        batch_op.drop_index(batch_op.f("ix_deployment_health_credential_id"))

    op.drop_table("deployment_health")
    with op.batch_alter_table("credential_models", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_credential_models_model_id"))

    op.drop_table("credential_models")
    with op.batch_alter_table("virtual_keys", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_virtual_keys_project_id"))

    op.drop_table("virtual_keys")
    with op.batch_alter_table("sessions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_sessions_owner_id"))

    op.drop_table("sessions")
    with op.batch_alter_table("route_versions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_route_versions_route_id"))

    op.drop_table("route_versions")
    op.drop_table("route_counters")
    op.drop_table("request_attempts")
    with op.batch_alter_table("credentials", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_credentials_provider_slug_priority"))
        batch_op.drop_index(batch_op.f("ix_credentials_pool_id"))

    op.drop_table("credentials")
    with op.batch_alter_table("usage_entries", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_usage_entries_state_lease_expires_at"))
        batch_op.drop_index(batch_op.f("ix_usage_entries_request_id"))
        batch_op.drop_index(batch_op.f("ix_usage_entries_provider_slug_created_at"))
        batch_op.drop_index(batch_op.f("ix_usage_entries_project_id_created_at"))
        batch_op.drop_index(batch_op.f("ix_usage_entries_pool_id_created_at"))
        batch_op.drop_index(batch_op.f("ix_usage_entries_model_id_created_at"))
        batch_op.drop_index(batch_op.f("ix_usage_entries_key_id_created_at"))
        batch_op.drop_index(batch_op.f("ix_usage_entries_credential_id_created_at"))
        batch_op.drop_index(batch_op.f("ix_usage_entries_created_at"))

    op.drop_table("usage_entries")
    op.drop_table("setup_tokens")
    op.drop_table("routes")
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_requests_status_created_at"))
        batch_op.drop_index(batch_op.f("ix_requests_retention_until"))
        batch_op.drop_index(batch_op.f("ix_requests_provider_slug_created_at"))
        batch_op.drop_index(batch_op.f("ix_requests_project_id_created_at"))
        batch_op.drop_index(batch_op.f("ix_requests_model_id_created_at"))
        batch_op.drop_index(batch_op.f("ix_requests_created_at"))

    op.drop_table("requests")
    op.drop_table("quota_pools")
    op.drop_table("provider_configs")
    op.drop_table("projects")
    op.drop_table("owners")
    op.drop_table("models")
    op.drop_table("master_key_state")
    with op.batch_alter_table("limits", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_limits_scope_type_scope_id"))

    op.drop_table("limits")
    with op.batch_alter_table("eval_runs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_eval_runs_created_at"))

    op.drop_table("eval_runs")
    with op.batch_alter_table("audit_events", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_audit_events_ts"))
        batch_op.drop_index(batch_op.f("ix_audit_events_resource_type_resource_id"))
        batch_op.drop_index(batch_op.f("ix_audit_events_action_ts"))

    op.drop_table("audit_events")
    op.drop_table("app_settings")
