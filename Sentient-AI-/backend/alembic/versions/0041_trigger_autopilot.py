"""Adds ``event_triggers.autopilot``, the owner's "Book without asking" switch on
an iMessage trigger (services.imessage.autopilot), guarded against it already existing.

Why it exists: the switch lets an iMessage trigger's run book a free restaurant
table and text the sender back with no approval card. Only the owner's own route
writes it; no tool takes it. Guarded like 0040: an adopted database built from
model metadata already has the column.

Revision ID: 0041_trigger_autopilot
Revises: 0040_message_cost
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0041_trigger_autopilot"
down_revision = "0040_message_cost"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    return "autopilot" in {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("event_triggers")
    }


def upgrade() -> None:
    if not _has_column():
        op.add_column(
            "event_triggers",
            sa.Column("autopilot", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table("event_triggers") as batch:
            batch.drop_column("autopilot")
