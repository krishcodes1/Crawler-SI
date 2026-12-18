"""Adds ``messages.cost_usd``, a reply's exact cost when it ran on more than one model
(null = priced from its tokens), guarded against it already existing.

Why it exists: a turn that failed over to a backup model, or that an agent team ran, has
its calls priced each on its own model; priced again from its summed tokens on the last
model, /usage, the per-reply cost line and the daily spend cap would show another figure.
Guarded like 0039: an adopted database built from model metadata already has the column.

Revision ID: 0040_message_cost
Revises: 0039_memory_origin
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0040_message_cost"
down_revision = "0039_memory_origin"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    return "cost_usd" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("messages")}


def upgrade() -> None:
    if not _has_column():
        op.add_column("messages", sa.Column("cost_usd", sa.Float(), nullable=True))


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table("messages") as batch:
            batch.drop_column("cost_usd")
