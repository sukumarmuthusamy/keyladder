"""observability and content capture: upstream/overhead timings on traces and attempts; trace_contents

* ``requests.upstream_ms``: time spent in upstream calls (sum of the dispatched attempts' latency);
  ``requests.overhead_ms``: gateway overhead (``total_ms - upstream_ms``).
* ``request_attempts.overhead_ms``: gateway time spent on the attempt before dispatch (admission, egress
  check, secret decrypt, request build). The attempt's upstream time is its existing ``latency_ms``.
* ``trace_contents``: opt-in captured content (scrubbed request messages and response text), one row per
  trace, with its own short expiry (``expires_at``). Deleted with its trace (``ON DELETE CASCADE``).

Existing rows keep NULL timings (they were not measured).

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_T = sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(none_as_null=True), "postgresql")


def upgrade() -> None:
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.add_column(sa.Column("upstream_ms", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("overhead_ms", sa.Integer(), nullable=True))
    with op.batch_alter_table("request_attempts", schema=None) as batch_op:
        batch_op.add_column(sa.Column("overhead_ms", sa.Integer(), nullable=True))
    op.create_table(
        "trace_contents",
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_messages", JSON_T, nullable=True),
        sa.Column("response_text", sa.Text(), nullable=True),
        sa.Column("truncated", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["requests.id"],
            name=op.f("fk_trace_contents_request_id_requests"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("request_id", name=op.f("pk_trace_contents")),
    )
    with op.batch_alter_table("trace_contents", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_trace_contents_expires_at"), ["expires_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("trace_contents", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_trace_contents_expires_at"))
    op.drop_table("trace_contents")
    with op.batch_alter_table("request_attempts", schema=None) as batch_op:
        batch_op.drop_column("overhead_ms")
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.drop_column("overhead_ms")
        batch_op.drop_column("upstream_ms")
