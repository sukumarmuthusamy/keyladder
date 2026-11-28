"""config_state: monotonically increasing configuration version (snapshot cache invalidation)

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "config_state",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_config_state_singleton")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_config_state")),
    )
    op.execute(sa.text("INSERT INTO config_state (id, version) VALUES (1, 1)"))


def downgrade() -> None:
    op.drop_table("config_state")
