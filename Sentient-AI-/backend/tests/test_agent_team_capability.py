"""The agent_team capability: on by default, low risk, and its settings —
two budgets in cents and three model overrides that are strings."""

import pytest
import pytest_asyncio

from services.capabilities import REGISTRY, settings_defaults
from services.capabilities.agent_team import KEY, TEAM_SETTINGS_DEFAULTS
from services.installation import InstallationService
from tests.conftest import make_user


@pytest_asyncio.fixture
async def svc_owner(session_factory):
    owner, _ = await make_user(session_factory, "team-settings@example.com")
    return InstallationService(session_factory), owner.id


def test_capability_is_registered_on_by_default():
    cap = next(c for c in REGISTRY if c.key == KEY)
    assert cap.default_enabled is True
    assert cap.risk == "low"
    assert cap.tools == ()


def test_settings_defaults():
    assert settings_defaults(KEY) == TEAM_SETTINGS_DEFAULTS == {
        "live_limit_cents": 100,
        "background_limit_cents": 15,
        "cheap_model": "",
        "standard_model": "",
        "strong_model": "",
    }


@pytest.mark.asyncio
async def test_model_override_is_stored_as_text(svc_owner):
    service, owner_id = svc_owner
    merged = await service.set_capability_settings(KEY, {"cheap_model": "claude-haiku-4-5"}, actor_id=owner_id)
    assert merged["cheap_model"] == "claude-haiku-4-5"
    merged = await service.set_capability_settings(KEY, {"cheap_model": ""}, actor_id=owner_id)
    assert merged["cheap_model"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [5, "a b", "x" * 101, "rm;-rf"])
async def test_model_override_refuses_bad_text(svc_owner, bad):
    service, owner_id = svc_owner
    with pytest.raises(ValueError):
        await service.set_capability_settings(KEY, {"cheap_model": bad}, actor_id=owner_id)


@pytest.mark.asyncio
async def test_a_number_setting_still_refuses_text(svc_owner):
    service, owner_id = svc_owner
    with pytest.raises(ValueError):
        await service.set_capability_settings(KEY, {"live_limit_cents": "25"}, actor_id=owner_id)
