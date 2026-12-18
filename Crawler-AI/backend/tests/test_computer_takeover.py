"""The owner takes over by moving the mouse: within one turn, a desktop act after
the pointer moved away from where Crawler's last act left it is refused (rule
``owner_took_over``) and the turn is stopped. Fake backend only.
"""

from __future__ import annotations

import pytest

from services.agent import cancel
from services.tools.computer.backend_fake import FakeApp, FakeBackend, FakeWindow, make_node
from services.tools.computer.toolkit import TAKEOVER_SLACK, ComputerToolkit

U = "takeover-user"


@pytest.fixture(autouse=True)
def _clean_stop():
    cancel.clear(U)
    yield
    cancel.clear(U)


async def _setup():
    fake = FakeBackend(
        [FakeApp("TextEdit", 1, [FakeWindow("Doc", (make_node("button", "Bold", handle="b"),))])],
        focused="b",
    )
    kit = ComputerToolkit(fake, cancel_flag=cancel.is_cancelled)
    assert (await kit.execute("observe", {"action": "outline"}, user_id=U))["ok"]
    return fake, kit


async def _click(kit, x=100, y=100):
    return await kit.execute("act", {"action": "click", "x": x, "y": y}, user_id=U)


@pytest.mark.asyncio
async def test_unmoved_pointer_lets_the_next_act_run():
    fake, kit = await _setup()
    with cancel.watching(U, cancel.mark(U)):
        assert (await _click(kit))["ok"]
        fake.pointer_at = (100 + TAKEOVER_SLACK, 100)  # a nudge is not a takeover
        second = await _click(kit, 120, 120)
        assert second["ok"], second
        assert not cancel.is_cancelled(U)
    assert [e for e in fake.events if e[0] == "click"] == [
        ("click", (100, 100), False),
        ("click", (120, 120), False),
    ]


@pytest.mark.asyncio
async def test_moved_pointer_refuses_and_stops_the_turn():
    fake, kit = await _setup()
    with cancel.watching(U, cancel.mark(U)):
        assert (await _click(kit))["ok"]
        fake.pointer_at = (400, 300)  # the owner grabbed the mouse
        result = await kit.execute("act", {"action": "key", "keys": "cmd+b"}, user_id=U)
        assert result["ok"] is False and result["refused"] is True
        assert result["rule"] == "owner_took_over"
        assert "moved the mouse" in result["error"]
        assert cancel.is_cancelled(U)
    assert [e[0] for e in fake.events] == ["click"]


@pytest.mark.asyncio
async def test_first_act_of_a_turn_is_never_refused():
    fake, kit = await _setup()
    with cancel.watching(U, cancel.mark(U)):
        assert (await _click(kit))["ok"]
    fake.pointer_at = (700, 500)
    # A new turn (the owner said "continue") or an approved act: own mark.
    with cancel.watching(U, cancel.mark(U)):
        assert (await _click(kit, 50, 50))["ok"]
        assert not cancel.is_cancelled(U)
