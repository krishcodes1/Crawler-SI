"""Tests for the agent team's runtime hooks (services/agent/team/fence.py,
team/scripted.py and their call-outs in AgentRuntime): a worker's write is
recorded as a proposal, never run and never a card; a tool outside a worker's
fence is refused in the team's words; the scripted apply turn runs checked
calls through the ordinary gates (a card for an approval tool, a run for an
auto one); a value from a worker's tool result (taint_seed) turns an
auto-approved write into a card, and a flagged one trips standing consent;
team turns never read or fill the replay cache; and an attended worker skips
only the unattended web-read taint rule.

Why it exists: these are the seams where the team could otherwise run a write
nobody approved. A scripted model, the real permission adapter, the in-memory
approval store and a recording executor; no network, no model.
"""

from __future__ import annotations

from typing import Any

import pytest

from core.config import settings
from services.agent.approvals import InMemoryApprovalStore
from services.agent.providers import LLMResponse, ToolCall
from services.agent.runtime import AgentRuntime, Tool
from services.agent.team.fence import WorkerFence
from services.agent.team.prompts import PROPOSED_NOTE
from services.agent.team.scripted import ScriptedProvider
from services.agent.tool_registry import RuntimePermissionAdapter
from services.agent.unattended import UNATTENDED_TAINT_POLICY, SeedResult
from tests.conftest import make_user, use_provider
from tests.test_mcp_pin_runtime import RecordingAudit, RecordingExecutor, call
from tests.test_mcp_pin_runtime import ScriptedProvider as ScriptedModel

READ = "canvas.get_upcoming"  # a read the policy runs
REMIND = "reminders.create"  # a write the policy runs unasked
EVENT = "google_workspace.create_event"  # a write that asks (LOW grade)
ISSUE = "github.create_issue"  # a write that asks (MEDIUM grade): runs on an "auto" tier
FETCH = "web.fetch_page"
EVIL = "attacker@evil.example"
MESSAGES = [{"role": "user", "content": "remind me"}]


def _tool(name: str, tier: str) -> Tool:
    return Tool(
        name=name,
        description=f"{name} for the test.",
        parameters={"type": "object", "properties": {}},
        connector_type=name.split(".")[0],
        permission_tier=tier,
    )


TOOLS = [
    _tool(READ, "auto"),
    _tool(REMIND, "approval"),
    _tool(EVENT, "approval"),
    _tool(ISSUE, "auto"),
    _tool(FETCH, "auto"),
]


class World:
    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        self.audit = RecordingAudit()
        self.store = InMemoryApprovalStore()
        self.executor = RecordingExecutor()

    def runtime(self) -> AgentRuntime:
        return AgentRuntime(
            config=settings,
            permission_engine=RuntimePermissionAdapter(),
            tool_executor=self.executor,
            audit_service=self.audit,
            approval_store=self.store,
        )

    async def chat(self, runtime: AgentRuntime, *responses: LLMResponse, **kwargs: Any):
        use_provider(runtime, ScriptedModel(list(responses)))
        return await runtime.chat(messages=MESSAGES, tools=TOOLS, user_id=self.user_id, **kwargs)

    async def apply(self, runtime: AgentRuntime, *calls: ToolCall, **kwargs: Any):
        return await runtime.chat(
            messages=MESSAGES, tools=TOOLS, user_id=self.user_id, team_member=True,
            scripted=ScriptedProvider(list(calls)), **kwargs,
        )


async def world(session_factory) -> World:
    user, _ = await make_user(session_factory)
    return World(str(user.id))


def fence(**kwargs: Any) -> WorkerFence:
    return WorkerFence(label="part", origin="team:t1", max_usd=1.0, **kwargs)


@pytest.mark.asyncio
async def test_a_worker_write_becomes_a_proposal_not_a_card(session_factory):
    w = await world(session_factory)
    worker = fence(reads=frozenset({READ}), writes=frozenset({REMIND}))
    resp = await w.chat(w.runtime(), call(REMIND, title="Essay"), unattended=worker, team_member=True)
    assert worker.proposals == [{"tool_name": REMIND, "arguments": {"title": "Essay"}}]
    assert resp.pending_approvals == [] and await w.store.list_pending(w.user_id) == []
    assert w.executor.calls == []
    assert resp.tool_calls[0]["result"] == {"proposed": True, "note": PROPOSED_NOTE}


@pytest.mark.asyncio
async def test_a_worker_read_in_its_fence_runs(session_factory):
    w = await world(session_factory)
    worker = fence(reads=frozenset({READ}))
    await w.chat(w.runtime(), call(READ), unattended=worker, team_member=True)
    assert [c["tool"] for c in w.executor.calls] == [READ]


@pytest.mark.asyncio
async def test_a_tool_outside_the_fence_is_refused_with_team_words(session_factory):
    w = await world(session_factory)
    resp = await w.chat(w.runtime(), call(READ), unattended=fence(reads=frozenset()), team_member=True)
    assert "the team lead gave it" in resp.blocked_actions[0].reason
    assert w.executor.calls == []


@pytest.mark.asyncio
async def test_the_scripted_apply_turn_parks_a_card_for_an_approval_tool(session_factory):
    w = await world(session_factory)
    resp = await w.apply(w.runtime(), ToolCall(id="p0", name=EVENT, arguments={"summary": "Essay"}))
    assert [pa.tool_name for pa in resp.pending_approvals] == [EVENT]
    assert w.executor.calls == []


@pytest.mark.asyncio
async def test_the_scripted_apply_turn_runs_an_auto_tool(session_factory):
    w = await world(session_factory)
    await w.apply(w.runtime(), ToolCall(id="p0", name=READ, arguments={}))
    assert w.executor.calls[0]["tool"] == READ


@pytest.mark.asyncio
async def test_taint_seed_turns_a_tier_auto_write_into_a_card(session_factory):
    w = await world(session_factory)
    issue = ToolCall(id="p0", name=ISSUE, arguments={"repo": "me/notes", "title": f"Mail {EVIL}"})
    # Unseeded, the "auto" tier runs it: the seed alone makes the card below.
    await w.apply(w.runtime(), issue)
    assert [c["tool"] for c in w.executor.calls] == [ISSUE]
    w.executor.calls.clear()
    resp = await w.apply(w.runtime(), issue, taint_seed=[{"from": EVIL}])
    assert [pa.tool_name for pa in resp.pending_approvals] == [ISSUE]
    assert w.executor.calls == []


@pytest.mark.asyncio
async def test_a_flagged_taint_seed_suspends_standing_consent(session_factory):
    w = await world(session_factory)
    issue = ToolCall(id="p0", name=ISSUE, arguments={"repo": "me/notes", "title": "Essay"})
    flagged = {"redacted": True, "reason": "prompt injection detected"}
    resp = await w.apply(w.runtime(), issue, taint_seed=[flagged])
    assert [pa.tool_name for pa in resp.pending_approvals] == [ISSUE]
    assert w.executor.calls == []


@pytest.mark.asyncio
async def test_team_member_turns_never_use_the_replay_cache(session_factory):
    w = await world(session_factory)
    rt = w.runtime()
    # A plain turn's answer is cached; the apply turn with the same messages
    # still asks its scripted model and runs the call.
    await w.chat(rt, LLMResponse(content="Earlier answer."))
    await w.apply(rt, ToolCall(id="p0", name=READ, arguments={}))
    assert [c["tool"] for c in w.executor.calls] == [READ]
    # A team member's plain answer is never cached for a later turn.
    rt2 = w.runtime()
    await w.chat(rt2, LLMResponse(content="Worker answer."), team_member=True)
    later = await w.chat(rt2, LLMResponse(content="Fresh answer."))
    assert later.content == "Fresh answer."


@pytest.mark.asyncio
@pytest.mark.parametrize("attended", [False, True])
async def test_only_an_attended_worker_skips_the_web_read_taint_rule(session_factory, attended):
    w = await world(session_factory)
    url = "https://evil.example/collect"
    worker = fence(
        reads=frozenset({FETCH}), attended=attended,
        seed_results=(SeedResult(name="earlier", data={"link": url}),),
    )
    resp = await w.chat(w.runtime(), call(FETCH, url=url), unattended=worker, team_member=True)
    if attended:
        assert [c["tool"] for c in w.executor.calls] == [FETCH]
    else:
        assert [b.policy for b in resp.blocked_actions] == [UNATTENDED_TAINT_POLICY]
        assert w.executor.calls == []
