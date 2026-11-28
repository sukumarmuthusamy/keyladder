"""integration state: circuit-breaker bookkeeping, pool cooldowns, credential billing

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("deployment_health", schema=None) as batch_op:
        batch_op.add_column(sa.Column("trip_count", sa.Integer(), server_default="0", nullable=False))
        batch_op.add_column(sa.Column("disabled_reason", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("probe_started_at", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("quota_pools", schema=None) as batch_op:
        batch_op.add_column(sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("credentials", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("billing", sa.String(length=16), server_default="unknown", nullable=False)
        )
        batch_op.create_check_constraint("billing", "billing IN ('free', 'paid', 'unknown')")


def downgrade() -> None:
    with op.batch_alter_table("credentials", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_credentials_billing"), type_="check")
        batch_op.drop_column("billing")
    with op.batch_alter_table("quota_pools", schema=None) as batch_op:
        batch_op.drop_column("cooldown_until")
    with op.batch_alter_table("deployment_health", schema=None) as batch_op:
        batch_op.drop_column("probe_started_at")
        batch_op.drop_column("disabled_reason")
        batch_op.drop_column("trip_count")
