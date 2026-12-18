"""Adds ``memories.origin`` (owner, agent, untrusted or system; not null) and
``memories.origin_detail`` (the page or app an untrusted memory was proposed
after reading), guarded against them already existing.

Why it exists: a memory the assistant proposed after reading a web page or an
email is shown and prompted differently from one the owner wrote. Existing rows
map from ``source``: the owner's become "owner", the assistant's "agent" (what
it read then was not recorded). Guarded like 0038: an adopted database built
from model metadata already has the columns.

Revision ID: 0039_memory_origin
Revises: 0038_message_team
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0039_memory_origin"
down_revision = "0038_message_team"
branch_labels = None
depends_on = None


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("memories")}


def upgrade() -> None:
    columns = _columns()
    if "origin" not in columns:
        op.add_column(
            "memories",
            sa.Column("origin", sa.String(16), nullable=False, server_default="system"),
        )
        op.execute("UPDATE memories SET origin = 'owner' WHERE source = 'user'")
        op.execute("UPDATE memories SET origin = 'agent' WHERE source = 'agent'")
    if "origin_detail" not in columns:
        op.add_column("memories", sa.Column("origin_detail", sa.String(120), nullable=True))


def downgrade() -> None:
    columns = _columns()
    with op.batch_alter_table("memories") as batch:
        if "origin_detail" in columns:
            batch.drop_column("origin_detail")
        if "origin" in columns:
            batch.drop_column("origin")
