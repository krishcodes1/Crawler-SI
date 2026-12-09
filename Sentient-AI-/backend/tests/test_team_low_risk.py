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

from services.agent import cancel as agent_cancel
from services.agent.permission_grants import CAP_NOTE, StandingConsent
from services.agent.risk import LOW_RISK_MAX_PER_TURN, RAN_WITHOUT_ASKING_HEADER
from services.agent.runtime import AgentRuntime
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


def stars(n: int) -> list[str]:
    return [f"18c2f0a9b1d2e{k:03d}" for k in range(n)]


def team_runtime(world, brain: Brain) -> AgentRuntime:  # noqa: F811
    rt = world.runtime()
    use_provider(rt, Seat(brain, CHAT), pair=(PROVIDER, CHAT))
    use_provider(rt, Seat(brain, CHEAP), pair=(PROVIDER, CHEAP))

    async def read():
        return SETTINGS

    rt.use_team_settings(read)
    return rt


def starring(ids: list[str], **kwargs) -> Brain:
    return Brain(
        plan=[plan(part("s1", [STAR]))],
        work_s1=[calls(*[(STAR, {"message_id": m, "add_label_ids": ["STARRED"]}) for m in ids]), "Proposed."],
        check_s1=[check(**{f"p{k}": "ok" for k in range(len(ids))})],
        **kwargs,
    )


async def ask(world, rt: AgentRuntime):  # noqa: F811
    return await rt.chat(
        messages=[{"role": "user", "content": REQUEST}], tools=world.tools(), user_id=world.user_id
    )


@pytest.mark.asyncio
async def test_apply_turns_share_one_low_risk_cap_and_one_note(world, google):  # noqa: F811
    await world.account_default("low_risk")
    await world.connect("low_risk")
    ids = stars(LOW_RISK_MAX_PER_TURN + 1)
    resp = await ask(world, team_runtime(world, starring(ids)))
    assert len(google.writes()) == LOW_RISK_MAX_PER_TURN
    [pending] = resp.pending_approvals
    assert pending.arguments["message_id"] == ids[-1] and pending.reason.endswith(CAP_NOTE)
    assert resp.content.count(RAN_WITHOUT_ASKING_HEADER) == 1
    assert f"(School Gmail), {LOW_RISK_MAX_PER_TURN} times" in resp.content


@pytest.mark.asyncio
async def test_a_stopped_reply_names_a_low_risk_change_once(world, google):  # noqa: F811
    await world.account_default("low_risk")
    await world.connect("low_risk")

    async def stop_at_reply(role: str) -> None:
        if role == "reply":
            agent_cancel.request_cancel(world.user_id)

    resp = await ask(world, team_runtime(world, starring(stars(1), on_call=stop_at_reply)))
    assert resp.team["status"] == "stopped" and len(google.writes()) == 1
    # The low-risk note says it; the plain reply's "I already did this" line does not repeat it.
    assert resp.content.count(RAN_WITHOUT_ASKING_HEADER) == 1
    assert "I already did this" not in resp.content


@pytest.mark.asyncio
async def test_the_team_starts_each_apply_turn_with_a_fresh_tripwire_position(world, google):  # noqa: F811
    await world.account_default("low_risk")
    await world.connect("low_risk")
    rt = team_runtime(world, starring(stars(3)))
    made: list[StandingConsent] = []
    real = rt.standing_consent

    def recording(user_id: str) -> StandingConsent:
        consent = real(user_id)
        reset, consent.turns = consent.next_turn, 0  # type: ignore[attr-defined]

        def next_turn() -> None:
            consent.turns += 1  # type: ignore[attr-defined]
            reset()

        consent.next_turn = next_turn  # type: ignore[method-assign]
        made.append(consent)
        return consent

    rt.standing_consent = recording  # type: ignore[method-assign]
    await ask(world, rt)
    # The team's one consent (made before any turn's own) reset once per apply turn.
    assert [c.turns for c in made if c.turns] == [3]  # type: ignore[attr-defined]


class _Call:
    name = "google_workspace.get_message"
    arguments: dict = {}


@pytest.mark.asyncio
async def test_next_turn_resets_the_tripwire_position_for_a_new_results_list():
    consent = StandingConsent(user_id="u")
    ok = {"name": "r", "result": {"ok": True}}
    flagged = {"name": "r", "result": {"redacted": True, "reason": "injection"}}

    async def watch(results: list) -> None:  # every decision first scans the turn's new results
        await consent.decide(_Call(), None, "blocked", False, unattended=False, results=results)

    await watch([ok, ok, ok])  # one turn of three results
    consent.next_turn()
    await watch([flagged])  # the next turn's first result
    assert consent.suspended
