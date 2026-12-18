"""Tests for the owner's in-app Google sign-in setup (/api/oauth/google/client):
the routes are owner-only, saving makes "Continue with Google" work at once
(resolve_client and the catalog pick the stored pair, no restart), the secret
is stored encrypted and never returned, logged or audited, the environment's
pair wins over the stored one (and saving is refused while it is set), bad
input is refused without being echoed, set and clear each leave one audit
row with booleans only, and a restart loads the stored pair again.

Why it exists: this pair is what lets every account on the install sign in
to Google, and its secret must only ever travel inward. No network: nothing
here reaches Google.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import pytest_asyncio
import structlog
from sqlalchemy import select

from api.routes import oauth as oauth_routes
from core.config import settings
from models.audit import AuditLog
from models.installation import Installation
from services.connectors import oauth_config
from services.connectors.google_workspace import OAUTH
from services.connectors.oauth_config import OAuthNotConfigured, resolve_client
from services.installation import InstallationService
from tests.conftest import auth_headers, make_user

OWNER = {"email": "owner@example.com", "password": "password-123", "name": "Owner"}
CLIENT_ID = "123456789012-abcdefghijklmnop.apps.googleusercontent.com"
# Built by concatenation so no scanner sees a literal secret.
SECRET = "GOCSPX-" + "TestOnly" * 3
PATH = "/api/oauth/google/client"
_MISSING = object()


@pytest_asyncio.fixture
async def env(client, session_factory, monkeypatch):
    """The installation service on app.state, no Google pair in the
    environment and none remembered from another test."""
    from main import app

    monkeypatch.setattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "")
    monkeypatch.setattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", "")
    oauth_config._app_clients.clear()
    installation = InstallationService(session_factory)
    previous = getattr(app.state, "installation", _MISSING)
    app.state.installation = installation
    try:
        yield SimpleNamespace(installation=installation)
    finally:
        oauth_config._app_clients.clear()
        if previous is _MISSING:
            if hasattr(app.state, "installation"):
                delattr(app.state, "installation")
        else:
            app.state.installation = previous


async def _owner(client) -> dict[str, str]:
    resp = await client.post("/api/setup/owner", json=OWNER)
    assert resp.status_code == 200, resp.text
    return auth_headers(resp.json()["access_token"])


async def _audit(session_factory) -> list[AuditLog]:
    async with session_factory() as s:
        rows = await s.execute(
            select(AuditLog).where(AuditLog.action == "google_sign_in_updated").order_by(AuditLog.seq)
        )
        return list(rows.scalars())


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
async def test_only_the_owner_reaches_the_setup(client, env, session_factory, method):
    await _owner(client)
    body = {"client_id": CLIENT_ID, "client_secret": SECRET}
    assert (await client.request(method, PATH, json=body)).status_code in (401, 403)
    _member, token = await make_user(session_factory, "member@example.com")
    member = await client.request(method, PATH, json=body, headers=auth_headers(token))
    assert member.status_code == 403
    assert oauth_config._app_clients == {}
    assert await _audit(session_factory) == []


@pytest.mark.asyncio
async def test_saving_turns_google_sign_in_on_at_once_and_never_returns_the_secret(
    client, env, session_factory, monkeypatch
):
    headers = await _owner(client)
    assert (await client.get(PATH, headers=headers)).json() == {
        "configured": False,
        "source": None,
        "client_id": None,
    }
    with pytest.raises(OAuthNotConfigured, match="set it up on the Apps page"):
        resolve_client(OAUTH, label="Google")

    with structlog.testing.capture_logs() as logs:
        monkeypatch.setattr(oauth_routes, "logger", structlog.get_logger(oauth_routes.__name__))
        saved = await client.put(
            PATH, json={"client_id": f"  {CLIENT_ID} ", "client_secret": SECRET}, headers=headers
        )
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"configured": True, "source": "app", "client_id": CLIENT_ID}
    assert SECRET not in saved.text
    assert SECRET not in repr(logs)

    # The broker and the Apps page see it without a restart.
    client_pair = resolve_client(OAUTH)
    assert (client_pair.client_id, client_pair.client_secret) == (CLIENT_ID, SECRET)
    assert SECRET not in repr(client_pair)
    types = (await client.get("/api/connectors/types", headers=headers)).json()
    google = next(t for t in types if t["key"] == "google_workspace")
    assert google["auth"]["oauth_configured"] is True
    assert SECRET not in (await client.get(PATH, headers=headers)).text

    # Stored encrypted; the audit row says only that it is configured.
    async with session_factory() as s:
        blob = (await s.execute(select(Installation.google_oauth_client))).scalar_one()
    assert blob and SECRET.encode() not in blob and CLIENT_ID.encode() not in blob
    (row,) = await _audit(session_factory)
    assert row.request_data == {"configured": True}

    cleared = await client.delete(PATH, headers=headers)
    assert cleared.json() == {"configured": False, "source": None, "client_id": None}
    with pytest.raises(OAuthNotConfigured):
        resolve_client(OAUTH)
    assert [r.request_data for r in await _audit(session_factory)] == [
        {"configured": True},
        {"configured": False},
    ]


@pytest.mark.asyncio
async def test_the_environment_wins_and_blocks_saving(client, env, session_factory, monkeypatch):
    headers = await _owner(client)
    assert (
        await client.put(PATH, json={"client_id": CLIENT_ID, "client_secret": SECRET}, headers=headers)
    ).status_code == 200

    env_id = "999-envclient.apps.googleusercontent.com"
    monkeypatch.setattr(settings, "GOOGLE_OAUTH_CLIENT_ID", env_id)
    monkeypatch.setattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", "env-" + "secret")
    assert resolve_client(OAUTH).client_id == env_id
    assert (await client.get(PATH, headers=headers)).json() == {
        "configured": True,
        "source": "env",
        "client_id": env_id,
    }
    refused = await client.put(
        PATH, json={"client_id": CLIENT_ID, "client_secret": SECRET}, headers=headers
    )
    assert refused.status_code == 409
    assert len(await _audit(session_factory)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"client_id": "123-abc.example.com", "client_secret": SECRET},
        {"client_id": "x" * 300 + ".apps.googleusercontent.com", "client_secret": SECRET},
        {"client_id": f"{CLIENT_ID}\n", "client_secret": "has space " + SECRET},
        {"client_id": CLIENT_ID, "client_secret": ""},
        {"client_id": CLIENT_ID, "client_secret": "s" * 256},
        {"client_id": CLIENT_ID},
        {"client_id": 7, "client_secret": SECRET},
        [CLIENT_ID, SECRET],
    ],
)
async def test_bad_input_is_refused_without_echoing_it(client, env, session_factory, body):
    headers = await _owner(client)
    response = await client.put(PATH, json=body, headers=headers)
    assert response.status_code == 422
    assert SECRET not in response.text and "abc.example.com" not in response.text
    assert "x" * 50 not in response.text and "s" * 50 not in response.text
    assert oauth_config._app_clients == {}
    assert await _audit(session_factory) == []


@pytest.mark.asyncio
async def test_a_restart_loads_the_saved_pair(client, env, session_factory):
    headers = await _owner(client)
    await client.put(PATH, json={"client_id": CLIENT_ID, "client_secret": SECRET}, headers=headers)
    oauth_config._app_clients.clear()  # a new process starts empty

    await InstallationService(session_factory).load_google_oauth_client()
    assert resolve_client(OAUTH).client_secret == SECRET


@pytest.mark.asyncio
async def test_set_and_clear_from_the_service(session_factory, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "")
    oauth_config._app_clients.clear()
    installation = InstallationService(session_factory)
    owner, _token = await make_user(session_factory)
    try:
        await installation.set_google_oauth_client((CLIENT_ID, SECRET), actor_id=owner.id)
        assert resolve_client(OAUTH).client_id == CLIENT_ID
        await installation.set_google_oauth_client(None, actor_id=owner.id)
        await installation.load_google_oauth_client()
        with pytest.raises(OAuthNotConfigured):
            resolve_client(OAUTH)
    finally:
        oauth_config._app_clients.clear()
