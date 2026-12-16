"""Adds ``installation.google_oauth_client``, the Google sign-in client pair the
owner pastes on the Apps page (one AES-256-GCM blob of client id and secret),
guarded against it already existing.

Why it exists: setting up "Continue with Google" used to mean editing
backend/.env and restarting. The pair now lives in the installation row
(services.installation), encrypted like the provider keys; the environment
still wins when it sets GOOGLE_OAUTH_CLIENT_ID. Guarded like 0041: an adopted
database built from model metadata already has the column.

Revision ID: 0042_google_oauth_client
Revises: 0041_trigger_autopilot
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0042_google_oauth_client"
down_revision = "0041_trigger_autopilot"
branch_labels = None
depends_on = None

_COLUMN = "google_oauth_client"


def _has_column() -> bool:
    return _COLUMN in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("installation")}


def upgrade() -> None:
    if not _has_column():
        op.add_column("installation", sa.Column(_COLUMN, sa.LargeBinary(), nullable=True))


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table("installation") as batch:
            batch.drop_column(_COLUMN)
