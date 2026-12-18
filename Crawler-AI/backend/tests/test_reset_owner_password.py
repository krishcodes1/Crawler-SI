"""Test for scripts/reset_owner_password.py: it picks the owner, the new password signs in, and the
old password and old sessions stop working.

Why it exists: it is the only way back in for an owner who forgot their password.
"""

from __future__ import annotations

import pytest

from scripts.reset_owner_password import find_owner, set_password
from tests.conftest import auth_headers, make_user


@pytest.mark.asyncio
async def test_reset_replaces_the_owners_password_and_sessions(client, session_factory):
    from models.user import User

    await make_user(session_factory, "friend@example.com")
    user, token = await make_user(session_factory, "owner@example.com")
    async with session_factory() as db:
        (await db.get(User, user.id)).is_admin = True
        await db.commit()

    async with session_factory() as db:
        owner = await find_owner(db)
        assert owner.email == "owner@example.com"
        await set_password(db, owner, "brand-new-password")

    async def login(password):
        body = {"email": "owner@example.com", "password": password}
        return (await client.post("/api/auth/login", json=body)).status_code

    assert await login("brand-new-password") == 200
    assert await login("password-123") == 401
    assert (await client.get("/api/auth/me", headers=auth_headers(token))).status_code == 401
