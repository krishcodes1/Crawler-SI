"""Tests for Touch ID sign-in: off until the owner turns it on with their password, a confirmed
finger signs in to that account only, and a refused one, another machine, a tunnel or another
website never does (nor even raises the prompt).

Why it exists: Guards against the owner's fingerprint signing in somebody else.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio

from services import touch_id
from tests.conftest import auth_headers, make_user

pytestmark = pytest.mark.asyncio

LOGIN = "/api/auth/touch-id/login"


@pytest.fixture
def finger(monkeypatch):
    """Stands in for the sensor; ``prompts`` counts how often it was asked."""

    class Finger:
        ok = True
        prompts = 0

    async def confirm(_reason: str) -> bool:
        Finger.prompts += 1
        return Finger.ok

    monkeypatch.setattr(touch_id, "available", lambda: True)
    monkeypatch.setattr(touch_id, "confirm", confirm)
    return Finger


@pytest.fixture
def call(client):
    """One request, by default from Crawler's own page on this Mac. ``client`` is here for its
    database override. A new peer is a new rate-limit bucket, so only 127.0.0.1 is shared."""
    from main import app

    async def _call(method, path, *, peer="127.0.0.1", base="http://localhost:3000", **kwargs):
        transport = httpx.ASGITransport(app=app, client=(peer, 54321))
        async with httpx.AsyncClient(transport=transport, base_url=base) as http:
            return await http.request(method, path, **kwargs)

    return _call


@pytest_asyncio.fixture
async def owner(session_factory):
    from models.user import User

    user, token = await make_user(session_factory, "owner@example.com")
    async with session_factory() as session:
        (await session.get(User, user.id)).is_admin = True
        await session.commit()
    return user, auth_headers(token)


async def _enable(call, headers, password="password-123"):
    return await call(
        "PUT", "/api/auth/touch-id", headers=headers, json={"current_password": password}
    )


async def test_off_until_the_owner_turns_it_on_with_their_password(
    call, finger, owner, session_factory
):
    _, headers = owner
    assert (await call("GET", "/api/auth/touch-id")).json() == {"available": True, "enabled": False}
    assert (await call("POST", LOGIN)).status_code == 403

    assert (await _enable(call, headers, "wrong-password")).status_code == 403
    _, other = await make_user(session_factory, "friend@example.com")
    assert (await _enable(call, auth_headers(other))).status_code == 403
    assert (await call("POST", LOGIN)).status_code == 403
    assert finger.prompts == 0

    assert (await _enable(call, headers)).status_code == 204
    assert (await call("GET", "/api/auth/touch-id")).json()["enabled"] is True


async def test_a_confirmed_finger_signs_in_to_the_owners_account(call, finger, owner):
    user, headers = owner
    await _enable(call, headers)
    response = await call("POST", LOGIN, headers={"Origin": "http://localhost:3000"})
    assert response.status_code == 200
    me = await call("GET", "/api/auth/me", headers=auth_headers(response.json()["access_token"]))
    assert me.json()["id"] == str(user.id)

    finger.ok = False
    assert (await call("POST", LOGIN)).status_code == 401

    finger.ok = True
    assert (await call("DELETE", "/api/auth/touch-id", headers=headers)).status_code == 204
    assert (await call("POST", LOGIN)).status_code == 403


@pytest.mark.parametrize(
    "where",
    [
        {"peer": f"2001:db8::{uuid.uuid4().hex[:4]}"},  # another machine
        {"base": "http://crawler.example.com"},  # a tunnel or a rebound domain
        {"headers": {"Origin": "https://evil.example"}},  # another website
        {"headers": {"Origin": "null"}},  # a sandboxed frame
        {"headers": {"Origin": "http://localhost:8080"}},  # another local app
    ],
)
async def test_nobody_else_can_raise_the_prompt(call, finger, owner, where):
    _, headers = owner
    await _enable(call, headers)
    assert (await call("POST", LOGIN, **where)).status_code == 403
    assert finger.prompts == 0


async def test_one_prompt_at_a_time():
    async with touch_id._prompt:
        with pytest.raises(touch_id.PromptBusy):
            await touch_id.confirm("sign in")
