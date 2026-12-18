"""Sets a new password for the owner's account, for an owner who has forgotten it.

Why it exists: there is no "forgot password" email on a self-hosted install. Whoever can read this
install's .env already controls its database, so running this adds no new way in. Run it from the
backend folder that holds .env; it asks for the password without showing it.
"""

from __future__ import annotations

import asyncio
import sys
from getpass import getpass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import settings  # noqa: E402
from core.database import async_session, engine  # noqa: E402
from core.security import hash_password  # noqa: E402
from models.audit import AuditStatus  # noqa: E402
from models.user import User  # noqa: E402
from services.audit import append_auth_event  # noqa: E402


async def find_owner(db: AsyncSession) -> User | None:
    query = select(User).where(User.is_admin, User.is_active).order_by(User.created_at)
    return (await db.execute(query)).scalars().first()


async def set_password(db: AsyncSession, owner: User, password: str) -> None:
    """Same effect as POST /api/auth/password: also signs out every existing session."""
    owner.hashed_password = hash_password(password)
    owner.token_epoch = (owner.token_epoch or 0) + 1
    await append_auth_event(
        db,
        user_id=owner.id,
        action="password_changed",
        status=AuditStatus.approved,
        endpoint="scripts/reset_owner_password.py",
        reason="reset on this computer; all outstanding tokens revoked",
    )
    await db.commit()


def ask_password() -> str:
    while True:
        password = getpass("New Crawler password (nothing shows as you type): ")
        if len(password) < settings.PASSWORD_MIN_LENGTH:
            print(f"Use at least {settings.PASSWORD_MIN_LENGTH} characters.")
        elif getpass("Type it again: ") != password:
            print("Those didn't match. Try again.")
        else:
            return password


async def main() -> int:
    try:
        async with async_session() as db:
            owner = await find_owner(db)
            if owner is None:
                print("This Crawler has no owner account yet.")
                return 1
            print(f"Your Crawler email is: {owner.email}")
            await set_password(db, owner, ask_password())
            print(f"Done. Sign in to Crawler as {owner.email} with the new password.")
            return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit("\nCancelled. Nothing changed.")
