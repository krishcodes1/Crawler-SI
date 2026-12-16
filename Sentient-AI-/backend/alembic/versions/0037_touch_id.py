"""Adds ``installation.touch_id_user_id``, the account this Mac's Touch ID signs in
to (null = off), guarded against it already existing.

Why it exists: Touch ID sign-in is opt-in and opens exactly one account. Guarded like 0025:
an adopted database built from model metadata already has the column.

Revision ID: 0037_touch_id
Revises: 0036_skills
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0037_touch_id"
down_revision = "0036_skills"
branch_labels = None
depends_on = None

_COLUMN = "touch_id_user_id"


def _has_column() -> bool:
    return _COLUMN in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("installation")}


def upgrade() -> None:
    if not _has_column():
        op.add_column("installation", sa.Column(_COLUMN, sa.Uuid(), nullable=True))


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table("installation") as batch:
            batch.drop_column(_COLUMN)
