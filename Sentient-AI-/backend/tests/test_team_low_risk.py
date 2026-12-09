"""Tests for the agent team's apply turns under standing consent
(services/agent/team/orchestrator.py with the permission tiers): all of a
task's apply turns share one StandingConsent, so the per-turn low-risk cap
holds across them and the note on changes made without asking is written
once.

Why it exists: the team applies each checked proposal in its own turn; with a
fresh consent per turn, twelve proposals would make twelve "small changes"
with no card and twelve notes. The real Google Workspace connector over a
MockTransport, the real permission adapter, executor and grant store (the
low-risk runtime harness); a scripted model; no network.
"""

from __future__ import annotations

import pytest

from services.agent.permission_grants import CAP_NOTE
from services.agent.risk import LOW_RISK_MAX_PER_TURN, RAN_WITHOUT_ASKING_HEADER
from tests.conftest import use_provider
from tests.test_low_risk_runtime import STAR, google, world  # noqa: F401 (fixtures)
from tests.test_team_orchestrator import (
    CHAT,
    CHEAP,
    PROVIDER,
    REQUEST,
    SETTINGS,
    Brain,
    Seat,
    calls,
    check,
    part,
    plan,
)


@pytest.mark.asyncio
async def test_apply_turns_share_one_low_risk_cap_and_one_note(world, google):  # noqa: F811
    await world.account_default("low_risk")
    await world.connect("low_risk")
    n = LOW_RISK_MAX_PER_TURN + 1
    ids = [f"18c2f0a9b1d2e{k:03d}" for k in range(n)]
    brain = Brain(
        plan=[plan(part("s1", [STAR]))],
        work_s1=[calls(*[(STAR, {"message_id": m, "add_label_ids": ["STARRED"]}) for m in ids]), "Proposed."],
        check_s1=[check(**{f"p{k}": "ok" for k in range(n)})],
    )
    rt = world.runtime()
    use_provider(rt, Seat(brain, CHAT), pair=(PROVIDER, CHAT))
    use_provider(rt, Seat(brain, CHEAP), pair=(PROVIDER, CHEAP))

    async def read():
        return SETTINGS

    rt.use_team_settings(read)
    resp = await rt.chat(
        messages=[{"role": "user", "content": REQUEST}], tools=world.tools(), user_id=world.user_id
    )
    assert len(google.writes()) == LOW_RISK_MAX_PER_TURN
    [pending] = resp.pending_approvals
    assert pending.arguments["message_id"] == ids[-1] and pending.reason.endswith(CAP_NOTE)
    assert resp.content.count(RAN_WITHOUT_ASKING_HEADER) == 1
    assert f"(School Gmail), {LOW_RISK_MAX_PER_TURN} times" in resp.content
