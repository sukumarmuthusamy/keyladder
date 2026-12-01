"""route drafts; key endpoint scope and per-request cost ceiling

* ``routes.draft_config``/``draft_comment``/``draft_updated_at``/``draft_base_version``: an unpublished
  draft of the route configuration (ADR 0010). Never routed; publishing turns it into a new version.
* ``virtual_keys.allowed_endpoints``: the ``/v1`` endpoints a key may call (NULL = all).
* ``virtual_keys.max_cost_micro_usd``: the key's per-request cost ceiling (NULL = none).

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_T = sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(none_as_null=True), "postgresql")


def upgrade() -> None:
    with op.batch_alter_table("routes", schema=None) as batch_op:
        batch_op.add_column(sa.Column("draft_config", JSON_T, nullable=True, comment="NULL = no draft"))
        batch_op.add_column(sa.Column("draft_comment", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("draft_updated_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("draft_base_version", sa.Integer(), nullable=True))
    with op.batch_alter_table("virtual_keys", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "allowed_endpoints",
                JSON_T,
                nullable=True,
                comment="chat, messages, embeddings, models; NULL = all",
            )
        )
        batch_op.add_column(
            sa.Column(
                "max_cost_micro_usd",
                sa.BigInteger(),
                nullable=True,
                comment="per-request cost ceiling; NULL = none",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("virtual_keys", schema=None) as batch_op:
        batch_op.drop_column("max_cost_micro_usd")
        batch_op.drop_column("allowed_endpoints")
    with op.batch_alter_table("routes", schema=None) as batch_op:
        batch_op.drop_column("draft_base_version")
        batch_op.drop_column("draft_updated_at")
        batch_op.drop_column("draft_comment")
        batch_op.drop_column("draft_config")
