"""ledger amount bounds: CHECK constraints on usage_entries amounts (review 3, N2)

Existing rows above a bound (e.g. a hostile upstream's 2**62 tokens stored before this release) are
clamped first and annotated, so the constraint can be added and admission never overflows again.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Keep in sync with keyladder.quota.admission (MAX_*_PER_ROW) and keyladder.db.models.
MAX_TOKENS = 2**31 - 1
MAX_COST = 10**12
MAX_REQUESTS = 1_000_000

COLUMNS = {
    "reserved_requests": MAX_REQUESTS,
    "settled_requests": MAX_REQUESTS,
    "reserved_input_tokens": MAX_TOKENS,
    "settled_input_tokens": MAX_TOKENS,
    "reserved_output_tokens": MAX_TOKENS,
    "settled_output_tokens": MAX_TOKENS,
    "reserved_cost_micro": MAX_COST,
    "settled_cost_micro": MAX_COST,
}


def amounts_check() -> str:
    return " AND ".join(f"{col} >= 0 AND {col} <= {bound}" for col, bound in COLUMNS.items())


def upgrade() -> None:
    entries = sa.table(
        "usage_entries",
        sa.column("note", sa.Text()),
        sa.column("usage_confidence", sa.String()),
        *(sa.column(col, sa.BigInteger()) for col in COLUMNS),
    )
    for col, bound in COLUMNS.items():
        c = entries.c[col]
        op.execute(
            entries.update()
            .where(c > bound)
            .values({col: bound, "usage_confidence": "estimated", "note": "clamped by migration 0003"})
        )
        op.execute(entries.update().where(c < 0).values({col: 0, "note": "clamped by migration 0003"}))
    with op.batch_alter_table("usage_entries", schema=None) as batch_op:
        batch_op.create_check_constraint("amounts_bounded", amounts_check())


def downgrade() -> None:
    with op.batch_alter_table("usage_entries", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_usage_entries_amounts_bounded"), type_="check")
