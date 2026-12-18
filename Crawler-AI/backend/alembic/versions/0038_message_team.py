"""Adds ``messages.team``, the agent-team summary saved with a reply (null = no team ran),
guarded against it already existing.

Why it exists: a reply the team answered keeps its plan, per-part status and cost so the
Team card survives a reload. Guarded like 0037: an adopted database built from model
metadata already has the column.

Revision ID: 0038_message_team
Revises: 0037_touch_id
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0038_message_team"
down_revision = "0037_touch_id"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    return "team" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("messages")}


def upgrade() -> None:
    if not _has_column():
        op.add_column("messages", sa.Column("team", sa.JSON(), nullable=True))


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table("messages") as batch:
            batch.drop_column("team")
