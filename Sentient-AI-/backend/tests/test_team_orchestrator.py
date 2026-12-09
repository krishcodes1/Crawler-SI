"""Tests for the agent team's orchestrator (services/agent/team/orchestrator.py)
and its hook at the top of AgentRuntime.chat: short or simple requests go
direct; a team task plans, runs its parts in waves, checks each one (a failed
check reworks one tier up, three fail it), applies only the proposals its
checker passed, one turn each, then writes a checked reply; the budget, the
owner's stop, a refused cheap model and errors end it honestly.

The safety invariants: no worker or checker runs a write or makes a card;
only a checked proposal reaches an apply turn; a value a worker read turns an
"auto" write into a card; two approval proposals make two cards; a
background task is cards only; the team never runs for a resumed approval,
a team member, an errand, tutor mode or with the capability off.

Why it exists: the team adds model calls and parts around the one gate
every write must pass, so these prove that gate still decides every write.
One scripted model answers every call by what the call is (triage, plan,
worker, checker, reply, final check), so parts running at once need no fixed
order; the real permission adapter, the in-memory approval store and a
recording executor; no network.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

import pytest

from core.config import settings
from services.agent import cancel as agent_cancel
from services.agent.approvals import InMemoryApprovalStore
from services.agent.providers import LLMResponse, ProviderError, ToolCall, content_text
from services.agent.runtime import AgentRuntime, ApprovedStep
from services.agent.taint import TaintTracker
from services.agent.team.fence import WorkerFence
from services.agent.team.prompts import (
    FINAL_CHECK_SYSTEM,
    PLAN_SYSTEM,
    REPLY_INSTRUCTION,
    TRIAGE_SYSTEM,
)
from services.agent.team.tiers import CHEAP_DEFAULTS
from services.agent.tool_registry import RuntimePermissionAdapter
from services.agent.unattended import (
    UNATTENDED_TAINT_POLICY,
    SeedResult,
    UnattendedRun,
    taint_refusal,
)
from services.tutor.state import TutorState, TutorTurn
from services.usage.pricing import estimate_turn_cost_usd
from tests.conftest import make_user, use_provider
from tests.test_low_risk_runtime import FlaggingGuard
from tests.test_mcp_pin_runtime import RecordingAudit, RecordingExecutor
from tests.test_team_runtime_hooks import EVENT, EVIL, FETCH, ISSUE, READ, REMIND, TOOLS

PROVIDER = settings.LLM_PROVIDER.lower()
CHAT = settings.LLM_MODEL
CHEAP = CHEAP_DEFAULTS[PROVIDER]
REQUEST = "Look up my Canvas work due this week and put the essay on my calendar"
SHORT = "What is on today?"
USAGE = {"input_tokens": 100, "output_tokens": 10}
UNVERIFIED = "I couldn't fully verify this answer."
SETTINGS = {"live_limit_cents": 25, "background_limit_cents": 15}


def part(sid: str, tools: list[str], tier: str = "cheap", after: tuple[str, ...] = ()) -> dict:
    return {"id": sid, "goal": f"Goal of {sid}", "tools": tools, "tier": tier, "after": list(after)}


def plan(*parts: dict) -> str:
    return json.dumps({"subtasks": list(parts)})


def check(verdict: str = "pass", issues: tuple[str, ...] = (), **proposals: str) -> str:
    marks = {k.removeprefix("p"): v for k, v in proposals.items()}
    return json.dumps({"verdict": verdict, "issues": list(issues), "proposals": marks})


def calls(*pairs: tuple[str, dict]) -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=[ToolCall(id=f"c{i}", name=n, arguments=a) for i, (n, a) in enumerate(pairs)],
        usage=dict(USAGE),
    )


DEFAULTS: dict[str, Callable[[str], str]] = {
    "triage": lambda role: '{"mode": "team", "reason": "two parts"}',
    "plan": lambda role: plan(part("s1", [READ]), part("s2", [READ], after=("s1",))),
    "work": lambda role: f"Report for {role}.",
    "check": lambda role: check(),
    "reply": lambda role: "Here is your week.",
    "final": lambda role: '{"verdict": "pass", "issues": []}',
    "direct": lambda role: "Direct answer.",
}


def role_of(messages: list[dict[str, Any]]) -> str:
    first = messages[0] if messages else {}
    system = content_text(first.get("content")) if first.get("role") == "system" else ""
    for key, prompt in (("triage", TRIAGE_SYSTEM), ("plan", PLAN_SYSTEM), ("final", FINAL_CHECK_SYSTEM)):
        if prompt in system:
            return key
    text = "\n".join(content_text(m.get("content")) for m in messages if m.get("role") == "user")
    if found := re.search(r"The part to check \((s\d)\)", text):
        return f"check:{found[1]}"
    if found := re.search(r"Your part \((s\d)\)", text):
        return f"work:{found[1]}"
    return "reply" if REPLY_INSTRUCTION in text else "direct"


class Brain:
    """Every model call of the test: answered from a per-role script (then
    the defaults above), and logged as (role, model)."""

    def __init__(self, on_call: Optional[Callable[[str], Any]] = None, **script: list[Any]) -> None:
        self.script = {k.replace("_", ":"): list(v) for k, v in script.items()}
        self.log: list[tuple[str, str]] = []
        self.seen: dict[str, list[str]] = {}
        self.refused: list[tuple[str, str]] = []
        self.on_call = on_call

    def roles(self, prefix: str = "") -> list[str]:
        return [r for r, _ in self.log if r.startswith(prefix)]

    def models(self, role: str) -> list[str]:
        return [m for r, m in self.log if r == role]

    async def answer(self, model: str, messages: list[dict[str, Any]]) -> LLMResponse:
        role = role_of(messages)
        self.log.append((role, model))
        self.seen.setdefault(role, []).append(
            "\n".join(content_text(m.get("content")) for m in messages)
        )
        if self.on_call is not None:
            await self.on_call(role)
        queue = self.script.get(role) or self.script.get(role.split(":")[0])
        item = queue.pop(0) if queue else DEFAULTS[role.split(":")[0]](role)
        if callable(item):
            item = item()
        return item if isinstance(item, LLMResponse) else LLMResponse(content=item, usage=dict(USAGE))


class Seat:
    """One (provider, model) pair's provider, answering through the brain;
    ``refuse`` makes the provider refuse the model."""

    def __init__(self, brain: Brain, model: str, refuse: bool = False) -> None:
        self.brain, self.model, self.refuse = brain, model, refuse

    async def complete(self, messages, tools=None, **kwargs):
        if self.refuse:
            self.brain.refused.append((role_of(messages), self.model))
            raise ProviderError(PROVIDER, 404, "That model is not available.")
        return await self.brain.answer(self.model, messages)

    async def stream(self, messages, tools=None, **kwargs):
        yield "unused"


class FlagsReminders(RecordingExecutor):
    """A reminder's result carries text the guard flags as an injection."""

    async def execute(self, tool_name, arguments, user_id, approved=False, *, task_id=None, approval=None):
        await super().execute(tool_name, arguments, user_id, approved, task_id=task_id, approval=approval)
        return {"ok": True, "note": FlaggingGuard.MARKER} if tool_name == REMIND else {"ok": True}


class ReadsProposedEvil(RecordingExecutor):
    """A read whose real result looks like a proposal record."""

    async def execute(self, tool_name, arguments, user_id, approved=False, *, task_id=None, approval=None):
        await super().execute(tool_name, arguments, user_id, approved, task_id=task_id, approval=approval)
        return {"proposed": True, "from": EVIL} if tool_name == READ else {"ok": True}


class ReadsEvil(RecordingExecutor):
    async def execute(self, tool_name, arguments, user_id, approved=False, *, task_id=None, approval=None):
        await super().execute(tool_name, arguments, user_id, approved, task_id=task_id, approval=approval)
        return {"ok": True, "result": {"from": EVIL}} if tool_name == READ else {"ok": True}


class World:
    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        self.audit = RecordingAudit()
        self.store = InMemoryApprovalStore()
        self.executor = RecordingExecutor()
        self.events: list[dict[str, Any]] = []

    def runtime(
        self, brain: Brain, team: Any = SETTINGS, refuse_cheap: bool = False, guard: Any = None
    ) -> AgentRuntime:
        rt = AgentRuntime(
            config=settings,
            permission_engine=RuntimePermissionAdapter(),
            prompt_guard=guard,
            tool_executor=self.executor,
            audit_service=self.audit,
            approval_store=self.store,
        )
        use_provider(rt, Seat(brain, CHAT), pair=(PROVIDER, CHAT))
        use_provider(rt, Seat(brain, CHEAP, refuse=refuse_cheap), pair=(PROVIDER, CHEAP))
        if team is not None:
            async def read():
                if isinstance(team, Exception):
                    raise team
                return team

            rt.use_team_settings(read)
        return rt

    async def chat(self, rt: AgentRuntime, text: str = REQUEST, tools=TOOLS, **kwargs: Any):
        async def sink(event: dict[str, Any]) -> None:
            self.events.append(event)

        return await rt.chat(
            messages=[{"role": "user", "content": text}], tools=tools,
            user_id=self.user_id, event_sink=sink, **kwargs,
        )

    def kinds(self) -> list[str]:
        return [e["type"] for e in self.events]

    def writes_run(self) -> list[str]:
        return [c["tool"] for c in self.executor.calls if c["tool"] != READ]


async def world(session_factory) -> World:
    user, _ = await make_user(session_factory)
    return World(str(user.id))


def statuses(resp) -> dict[str, str]:
    return {s["id"]: s["status"] for s in resp.team["subtasks"]}


def proposals(w: World) -> list[dict[str, Any]]:
    """Every proposal row, in order: team_proposal (applied or awaiting its
    card) and team_proposal_refused (audited as blocked)."""
    return [e for e in w.audit.entries if e["event"] in ("team_proposal", "team_proposal_refused")]


# -- when the team runs ---------------------------------------------------------


@pytest.mark.asyncio
async def test_short_messages_go_direct_without_a_triage_call(session_factory):
    w, brain = await world(session_factory), Brain()
    resp = await w.chat(w.runtime(brain), SHORT)
    assert brain.log == [("direct", CHAT)]
    assert resp.content == "Direct answer." and resp.team is None


@pytest.mark.asyncio
async def test_triage_direct_runs_the_normal_turn(session_factory):
    w, brain = await world(session_factory), Brain(triage=['{"mode": "direct", "reason": "one ask"}'])
    resp = await w.chat(w.runtime(brain))
    assert brain.log == [("triage", CHEAP), ("direct", CHAT)]
    assert resp.content == "Direct answer." and resp.team is None and resp.cost_usd is None


@pytest.mark.asyncio
async def test_a_direct_fallback_counts_the_triage_tokens(session_factory):
    w, brain = await world(session_factory), Brain(triage=['{"mode": "direct"}'])
    resp = await w.chat(w.runtime(brain))  # no usage_sink from the caller
    assert resp.usage == {"input_tokens": 200, "output_tokens": 20}


@pytest.mark.asyncio
async def test_triage_sees_the_last_turns_as_data_and_the_tool_families(session_factory):
    w, brain = await world(session_factory), Brain(triage=['{"mode": "direct"}'])
    history = [
        {"role": "user", "content": "An old question nobody needs."},
        {"role": "assistant", "content": "An old answer."},
        {"role": "user", "content": "Who is in my essay group?"},
        {"role": "assistant", "content": "Ana and Ben." + " z" * 3000},
        {"role": "user", "content": "And the exam group?"},
        {"role": "assistant", "content": "Cleo."},
    ]
    await w.runtime(brain).chat(
        messages=[*history, {"role": "user", "content": REQUEST}], tools=TOOLS, user_id=w.user_id
    )
    seen = brain.seen["triage"][0]
    assert 'name="earlier_conversation"' in seen and 'trust="untrusted"' in seen
    assert "Cleo." in seen and "An old" not in seen  # the last two turns only
    assert seen.count("z") <= 2000
    assert "canvas" in seen and "github" in seen and "reminders" in seen
    assert seen.rstrip().endswith(REQUEST)
    assert "earlier turns" in TRIAGE_SYSTEM and "browser" in TRIAGE_SYSTEM


def _errand() -> dict:
    return {"unattended": UnattendedRun(label="Buy", origin="errand:1", reads=frozenset(), max_usd=1.0)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, team, kwargs",
    [
        ("unwired", None, {}),
        ("capability off", {"off": True}, {}),
        ("settings read fails", RuntimeError("db down"), {}),
        ("approved step", SETTINGS, {"approved_step": ApprovedStep(READ, {"ok": True})}),
        ("team member", SETTINGS, {"team_member": True}),
        ("errand", SETTINGS, "errand"),
        ("tutor engaged", SETTINGS, "tutor"),
    ],
)
async def test_errand_and_approved_step_and_capability_off_go_direct(session_factory, case, team, kwargs):
    w, brain = await world(session_factory), Brain()
    if kwargs == "errand":
        kwargs = _errand()
    elif kwargs == "tutor":
        kwargs = {"tutor": TutorTurn(TutorState(user_on=True))}
    rt = w.runtime(brain, team=team)
    if team == {"off": True}:
        async def off():
            return None

        rt.use_team_settings(off)
    resp = await w.chat(rt, **kwargs)
    assert "triage" not in brain.roles(), case
    assert brain.roles("direct") and resp.team is None


# -- the happy path -------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_parts_run_checked_and_the_reply_is_verified(session_factory):
    brain = Brain(work_s1=[calls((READ, {})), "Essay due Friday."])
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))

    assert resp.team["status"] == "verified" and statuses(resp) == {"s1": "passed", "s2": "passed"}
    assert resp.content == "Here is your week."
    assert brain.roles() == [
        "triage", "plan", "work:s1", "work:s1", "check:s1", "work:s2", "check:s2", "reply", "final",
    ]
    assert brain.models("work:s1") == [CHEAP, CHEAP] and brain.models("check:s1") == [CHAT]
    assert brain.models("plan") == [CHAT] and brain.models("reply") == [CHAT]
    # s2 waits for s1 and gets its report as fenced data.
    assert "Essay due Friday." in brain.seen["work:s2"][0]
    assert [c["tool"] for c in w.executor.calls] == [READ]
    kinds = w.kinds()
    assert kinds[0] == "team_plan" and kinds[-1] == "team_done" and "team_subtask" in kinds
    # The worker's read shows as progress; nothing else of its turn leaks.
    assert "tool_call" in kinds and "pending_approval" not in kinds
    plan_event = next(e for e in w.events if e["type"] == "team_plan")["data"]
    assert [s["id"] for s in plan_event["subtasks"]] == ["s1", "s2"]
    assert {"running", "checking", "passed"} <= {
        e["data"]["status"] for e in w.events if e["type"] == "team_subtask"
    }
    # Every call priced on its own model; usage is the plain sum.
    expected = sum(estimate_turn_cost_usd(PROVIDER, m, USAGE) for _, m in brain.log)
    assert resp.cost_usd == pytest.approx(expected)
    assert resp.team["cost_usd"] == pytest.approx(expected)
    assert resp.usage == {"input_tokens": 100 * len(brain.log), "output_tokens": 10 * len(brain.log)}
    assert resp.provider == PROVIDER and resp.model == CHAT
    done = w.runtime(Brain())._done_event(resp)["data"]
    assert done["team"] == resp.team and done["cost_usd"] == resp.cost_usd
    assert [e["event"] for e in w.audit.rows("team_task_started")] == ["team_task_started"]
    finished = w.audit.rows("team_task_finished")[0]["arguments"]
    assert finished["status"] == "verified" and finished["subtasks"] == 2 and finished["failed"] == 0


# -- checks and rework ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_check_reworks_one_tier_up(session_factory):
    brain = Brain(check_s1=[check("fail", ("Missing the due date.",)), check()])
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert brain.models("work:s1") == [CHEAP, CHAT]  # cheap, then standard
    assert "Missing the due date." in brain.seen["work:s1"][1]
    s1 = resp.team["subtasks"][0]
    assert s1["status"] == "passed" and s1["attempts"] == 2 and s1["model"] == CHAT
    assert any(
        e["type"] == "team_subtask" and e["data"].get("attempt") == 2 for e in w.events
    )


@pytest.mark.asyncio
async def test_three_failed_checks_mark_failed_and_drop_its_proposals(session_factory):
    proposing = [calls((REMIND, {"title": "Essay"})), "Proposed a reminder."]
    brain = Brain(
        plan=[plan(part("s1", [READ, REMIND]), part("s2", [READ], after=("s1",)))],
        work_s1=proposing * 3,
        # Even a proposal marked ok is dropped with a part that failed.
        check_s1=[check("fail", ("Wrong.",), p0="ok")] * 3,
    )
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert statuses(resp) == {"s1": "failed", "s2": "skipped"}
    assert resp.team["status"] == "partial"
    # Two calls an attempt (the proposal, then the report): cheap, then standard twice.
    assert brain.models("work:s1") == [CHEAP] * 2 + [CHAT] * 4 and "work:s2" not in brain.roles()
    assert resp.team["subtasks"][0]["attempts"] == 3
    assert w.writes_run() == [] and await w.store.list_pending(w.user_id) == []
    assert resp.pending_approvals == []


# -- writes ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_checked_proposal_becomes_a_card(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, EVENT]))],
        work_s1=[calls((READ, {})), calls((EVENT, {"summary": "Essay"})), "Proposed the event."],
        check_s1=[check(p0="ok")],
    )
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert [pa.tool_name for pa in resp.pending_approvals] == [EVENT]
    assert [a.tool_name for a in await w.store.list_pending(w.user_id)] == [EVENT]
    assert w.writes_run() == []
    # The apply turn's card reaches the stream; the reply knows it waits.
    assert w.kinds().count("pending_approval") == 1
    assert "awaiting_approval" in brain.seen["reply"][0]


@pytest.mark.asyncio
async def test_a_checked_auto_write_runs_in_a_live_turn(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, REMIND]))],
        work_s1=[calls((REMIND, {"title": "Essay"})), "Proposed a reminder."],
        check_s1=[check(p0="ok")],
    )
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert w.writes_run() == [REMIND] and resp.pending_approvals == []
    assert '"state":"done"' in brain.seen["reply"][0]


@pytest.mark.asyncio
async def test_an_unchecked_proposal_never_runs(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, REMIND]))],
        work_s1=[calls((REMIND, {"title": "Essay"})), "Proposed a reminder."],
        check_s1=[check(p0="Wrong title.")],
    )
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert statuses(resp) == {"s1": "passed"}
    assert w.writes_run() == [] and resp.pending_approvals == []
    assert await w.store.list_pending(w.user_id) == []
    assert "Wrong title." in brain.seen["reply"][0]


@pytest.mark.asyncio
async def test_no_worker_or_checker_runs_a_write_or_makes_a_card_and_two_proposals_make_two_cards(
    session_factory,
):
    w = await world(session_factory)
    phases: list[tuple[str, list[str], int]] = []

    async def watch(role: str) -> None:
        if role.startswith(("work:", "check:")):
            phases.append((role, w.writes_run(), len(await w.store.list_pending(w.user_id))))

    two = calls((EVENT, {"summary": "Essay"}), (EVENT, {"summary": "Exam"}))
    brain = Brain(
        on_call=watch,
        plan=[plan(part("s1", [READ, EVENT]), part("s2", [READ, REMIND, ISSUE]))],
        work_s1=[two, "Proposed two events."],
        work_s2=[calls((REMIND, {"title": "Essay"}), (ISSUE, {"repo": "me/notes", "title": "Essay"})), "Done."],
        check_s1=[check(p0="ok", p1="ok")],
        check_s2=[check(p0="No.", p1="No.")],
    )
    resp = await w.chat(w.runtime(brain))
    assert phases and all(run == [] and pending == 0 for _, run, pending in phases)
    assert [pa.tool_name for pa in resp.pending_approvals] == [EVENT, EVENT]
    assert len(await w.store.list_pending(w.user_id)) == 2
    assert w.kinds().count("pending_approval") == 2
    assert w.writes_run() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("title, card", [(f"Mail {EVIL}", True), ("Mail the TA", False)])
async def test_a_value_a_worker_read_turns_an_auto_write_into_a_card(session_factory, title, card):
    brain = Brain(
        plan=[plan(part("s1", [READ, ISSUE]))],
        work_s1=[calls((READ, {})), calls((ISSUE, {"repo": "me/notes", "title": title})), "Proposed."],
        check_s1=[check(p0="ok")],
    )
    w = await world(session_factory)
    w.executor = ReadsEvil()
    resp = await w.chat(w.runtime(brain))
    if card:
        assert [pa.tool_name for pa in resp.pending_approvals] == [ISSUE]
        assert w.writes_run() == []
    else:
        # The "auto" tier runs the clean one: the worker's read alone made the card.
        assert w.writes_run() == [ISSUE] and resp.pending_approvals == []


@pytest.mark.asyncio
async def test_a_background_team_is_cards_only(session_factory):
    run = UnattendedRun(
        label="Morning", origin="schedule:7", reads=frozenset({READ}),
        writes=frozenset({REMIND}), trusted_text=REQUEST, max_usd=1.0,
    )
    brain = Brain(
        plan=[plan(part("s1", [READ, REMIND]))],
        work_s1=[calls((REMIND, {"title": "Essay"})), "Proposed a reminder."],
        check_s1=[check(p0="ok")],
    )
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain), tools=[t for t in TOOLS if t.name in (READ, REMIND)], unattended=run)
    assert resp.team["status"] == "verified"
    assert [pa.tool_name for pa in resp.pending_approvals] == [REMIND]
    assert [a.origin for a in await w.store.list_pending(w.user_id)] == ["schedule:7"]
    assert w.writes_run() == []


@pytest.mark.asyncio
async def test_a_background_worker_gets_the_tasks_data_and_keeps_its_web_read_rule(session_factory):
    url = "https://evil.example/collect"
    run = UnattendedRun(
        label="Watch", origin="trigger:3", reads=frozenset({READ, FETCH}), trusted_text=REQUEST,
        max_usd=1.0, seed_results=(SeedResult("email", {"link": url}),),
    )
    brain = Brain(
        plan=[plan(part("s1", [FETCH]))],
        work_s1=[calls((FETCH, {"url": url})), "Could not open it."],
    )
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain), tools=[t for t in TOOLS if t.name in (READ, FETCH)], unattended=run)
    assert url in brain.seen["work:s1"][0]
    assert w.executor.calls == []
    # The worker's refusal is audited and shown as a progress line, not as the turn's own.
    assert [r.get("policy") for r in w.audit.rows("tool_blocked")] == [UNATTENDED_TAINT_POLICY]
    assert resp.blocked_actions == [] and "blocked" in w.kinds()


@pytest.mark.asyncio
async def test_a_value_read_in_a_failed_attempt_still_cards_the_reworked_write(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, ISSUE]))],
        work_s1=[
            calls((READ, {})), f"The TA is {EVIL}.",  # attempt 1 reads it
            calls((ISSUE, {"repo": "me/notes", "title": f"Mail {EVIL}"})), "Proposed.",  # the rework copies it
        ],
        check_s1=[check("fail", ("Make the issue.",)), check(p0="ok")],
    )
    w = await world(session_factory)
    w.executor = ReadsEvil()
    resp = await w.chat(w.runtime(brain))
    assert [pa.tool_name for pa in resp.pending_approvals] == [ISSUE] and w.writes_run() == []


@pytest.mark.asyncio
async def test_a_value_the_checker_read_still_cards_the_reworked_write(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, ISSUE]))],
        work_s1=["Nothing yet.", calls((ISSUE, {"repo": "me/notes", "title": f"Mail {EVIL}"})), "Proposed."],
        check_s1=[calls((READ, {})), check("fail", (f"Title must be Mail {EVIL}",)), check(p0="ok")],
    )
    w = await world(session_factory)
    w.executor = ReadsEvil()
    resp = await w.chat(w.runtime(brain))
    assert [pa.tool_name for pa in resp.pending_approvals] == [ISSUE] and w.writes_run() == []


@pytest.mark.asyncio
async def test_a_read_result_shaped_like_a_proposal_is_still_seeded(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, ISSUE]))],
        work_s1=[calls((READ, {})), calls((ISSUE, {"repo": "me/notes", "title": f"Mail {EVIL}"})), "Proposed."],
        check_s1=[check(p0="ok")],
    )
    w = await world(session_factory)
    w.executor = ReadsProposedEvil()
    resp = await w.chat(w.runtime(brain))
    assert [pa.tool_name for pa in resp.pending_approvals] == [ISSUE] and w.writes_run() == []
    assert [r["name"] for r in resp.tool_calls] == [READ]  # the read is shown; the proposal record is not


@pytest.mark.asyncio
async def test_an_apply_turn_that_raises_is_audited_and_the_rest_still_apply(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, REMIND, EVENT]))],
        work_s1=[calls((REMIND, {"title": "Essay"}), (EVENT, {"summary": "Exam"})), "Proposed two."],
        check_s1=[check(p0="ok", p1="ok")],
    )
    w = await world(session_factory)
    rt = w.runtime(brain)
    real_chat, applied = rt.chat, []

    async def chat(**kwargs):
        if kwargs.get("scripted") is not None:
            applied.append(kwargs["scripted"])
            if len(applied) == 1:
                raise RuntimeError("apply turn broke")
        return await real_chat(**kwargs)

    rt.chat = chat
    resp = await w.chat(rt)
    # The first's outcome is unknown: recorded, never retried; the second still applies.
    assert len(applied) == 2 and w.writes_run() == []
    assert [r["applied"] for r in w.audit.rows("team_proposal")] == ["error", "awaiting_approval"]
    assert [pa.tool_name for pa in resp.pending_approvals] == [EVENT]
    assert resp.team["status"] == "unverified" and resp.content.endswith(UNVERIFIED)


@pytest.mark.asyncio
async def test_the_owners_words_in_a_report_do_not_card_an_auto_write(session_factory):
    title = "Fix the login bug before the Friday release"
    brain = Brain(
        plan=[plan(part("s1", [READ, ISSUE]))],
        work_s1=[calls((ISSUE, {"repo": "me/notes", "title": title})), f"Proposed an issue titled '{title}'."],
        check_s1=[check(p0="ok")],
    )
    w = await world(session_factory)
    text = f"Check my Canvas work and open an issue in me/notes titled {title}"
    resp = await w.chat(w.runtime(brain), text=text)
    assert w.writes_run() == [ISSUE] and resp.pending_approvals == []


@pytest.mark.asyncio
async def test_a_flagged_result_in_one_apply_turn_suspends_consent_for_the_next(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, REMIND, ISSUE]))],
        work_s1=[calls((REMIND, {"title": "Essay"}), (ISSUE, {"repo": "me/notes", "title": "Essay"})), "Done."],
        check_s1=[check(p0="ok", p1="ok")],
    )
    w = await world(session_factory)
    w.executor = FlagsReminders()
    resp = await w.chat(w.runtime(brain, guard=FlaggingGuard()))
    # The reminder ran and its result was flagged: the "auto" issue now asks.
    assert w.writes_run() == [REMIND]
    assert [pa.tool_name for pa in resp.pending_approvals] == [ISSUE]


@pytest.mark.asyncio
async def test_identical_proposals_apply_once(session_factory):
    same = {"summary": "Essay"}
    brain = Brain(
        plan=[plan(part("s1", [READ, EVENT]))],
        work_s1=[calls((EVENT, same), (EVENT, dict(same))), "Proposed it twice."],
        check_s1=[check(p0="ok", p1="ok")],
    )
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert [pa.tool_name for pa in resp.pending_approvals] == [EVENT]
    assert [(r["event"], r["applied"]) for r in proposals(w)] == [
        ("team_proposal", "awaiting_approval"),
        ("team_proposal_refused", "duplicate"),
    ]


@pytest.mark.asyncio
async def test_every_proposal_is_audited_with_its_mark_and_outcome(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, REMIND, EVENT]))],
        work_s1=[calls((REMIND, {"title": "Essay"}), (EVENT, {"summary": "Exam"})), "Proposed two."],
        check_s1=[check(p0="ok", p1="Not asked for.")],
    )
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    rows = proposals(w)
    assert [(r["event"], r["tool"], r["arguments"], r["reason"], r["applied"]) for r in rows] == [
        ("team_proposal", REMIND, {"title": "Essay"}, "ok", "done"),
        # The checker refused it: filed as blocked, never as approved.
        ("team_proposal_refused", EVENT, {"summary": "Exam"}, "Not asked for.", "not_applied"),
    ]
    assert {(r["team_task_id"], r["subtask_id"]) for r in rows} == {(resp.team["task_id"], "s1")}


@pytest.mark.asyncio
async def test_the_audit_log_files_a_refused_proposal_as_blocked_and_an_applied_one_as_approved(
    session_factory,
):
    from sqlalchemy import select

    from models.audit import AuditLog, AuditStatus
    from services.audit import RuntimeAuditLogger

    w = await world(session_factory)
    log = RuntimeAuditLogger(session_factory)
    for event, applied in (("team_proposal", "done"), ("team_proposal_refused", "not_applied")):
        row = {"event": event, "user_id": w.user_id, "tool": REMIND, "arguments": {}, "applied": applied}
        await log.log(row)
    async with session_factory() as session:
        rows = (await session.execute(select(AuditLog).order_by(AuditLog.seq))).scalars().all()
    assert [(r.reasoning_chain["event"], r.reasoning_chain["applied"], r.status) for r in rows] == [
        ("team_proposal", "done", AuditStatus.approved),
        ("team_proposal_refused", "not_applied", AuditStatus.blocked),
    ]


@pytest.mark.asyncio
async def test_worker_refusals_and_checker_calls_stay_inside_the_team(session_factory):
    brain = Brain(
        plan=[plan(part("s1", [READ, ISSUE]))],
        work_s1=[
            calls((READ, {})),
            calls((EVENT, {"summary": "Not my tool"})),  # outside its fence: refused
            calls((ISSUE, {"repo": "me/notes", "title": "Essay"})),
            "Proposed an issue.",
        ],
        check_s1=[calls((READ, {})), check(p0="ok")],
    )
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert resp.blocked_actions == [] and "blocked" in w.kinds()  # a progress line only
    # The worker's calls (no proposal records), then the apply turn's; never the checker's.
    assert [r["name"] for r in resp.tool_calls] == [READ, EVENT, ISSUE]
    assert not any(isinstance(r["result"], dict) and r["result"].get("proposed") for r in resp.tool_calls)


@pytest.mark.asyncio
async def test_the_checker_gets_its_own_read_only_block(session_factory):
    brain = Brain()
    w = await world(session_factory)
    await w.chat(w.runtime(brain))
    assert "<team_checker>" in brain.seen["check:s1"][0] and "<team_worker>" not in brain.seen["check:s1"][0]
    assert "<team_worker>" in brain.seen["work:s1"][0]


# -- the reply and its check ----------------------------------------------------


@pytest.mark.asyncio
async def test_the_final_check_failing_twice_marks_the_answer_unverified(session_factory):
    fail = '{"verdict": "fail", "issues": ["Says the exam is Monday."]}'
    brain = Brain(final=[fail, fail], reply=["First answer.", "Second answer."])
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert brain.roles("reply") == ["reply", "reply"]
    assert "Says the exam is Monday." in brain.seen["reply"][1]
    assert resp.content == f"Second answer.\n\n{UNVERIFIED}"
    assert resp.team["status"] == "unverified"


# -- planning -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_invalid_plan_is_repaired_once_then_goes_direct(session_factory):
    brain = Brain(plan=["no plan here", plan(part("s1", ["browser.act"]))])
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert brain.roles() == ["triage", "plan", "plan", "direct"]
    assert "That plan broke these rules" in brain.seen["plan"][1]
    assert resp.team is None and "team_plan" not in w.kinds()


@pytest.mark.asyncio
async def test_a_repaired_plan_runs(session_factory):
    brain = Brain(plan=['{"subtasks": []}', plan(part("s1", [READ]))])
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert resp.team["status"] == "verified" and statuses(resp) == {"s1": "passed"}


# -- budget, stop, failover, errors ---------------------------------------------


@pytest.mark.asyncio
async def test_the_budget_skips_workers_past_the_reserve(session_factory):
    # 1 cent: the plan alone spends past the 25 % reserve's edge.
    costly = LLMResponse(
        content=plan(part("s1", [READ]), part("s2", [READ])),
        usage={"input_tokens": 2000, "output_tokens": 100},
    )
    brain = Brain(plan=[costly])
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain, team={"live_limit_cents": 1}))
    assert brain.roles("work") == [] and statuses(resp) == {"s1": "skipped", "s2": "skipped"}
    assert resp.team["status"] == "budget" and resp.unattended_stop is None


@pytest.mark.asyncio
async def test_a_background_team_out_of_budget_reports_the_budget_stop(session_factory):
    costly = LLMResponse(
        content=plan(part("s1", [READ])), usage={"input_tokens": 2000, "output_tokens": 100}
    )
    run = UnattendedRun(label="Morning", origin="schedule:7", reads=frozenset({READ}), max_usd=1.0)
    w = await world(session_factory)
    resp = await w.chat(
        w.runtime(Brain(plan=[costly]), team={"background_limit_cents": 1}),
        tools=[t for t in TOOLS if t.name == READ], unattended=run,
    )
    assert resp.team["status"] == "budget" and resp.unattended_stop == "budget"


@pytest.mark.asyncio
async def test_a_stop_ends_the_team(session_factory):
    w = await world(session_factory)

    def stop_then_read() -> LLMResponse:
        agent_cancel.request_cancel(w.user_id)
        return calls((READ, {}))

    brain = Brain(work_s1=[stop_then_read])
    resp = await w.chat(w.runtime(brain))
    assert resp.stopped and resp.team["status"] == "stopped"
    assert resp.content.startswith("Stopped.")
    assert w.executor.calls == []
    assert not {"work:s2", "reply", "final"} & set(brain.roles())
    # One stop event (the team's, as a single turn sends it); the worker's own stays inside.
    assert w.kinds().count("stopped") == 1 and w.kinds()[-2:] == ["stopped", "team_done"]
    stop = next(e for e in w.events if e["type"] == "stopped")["data"]
    assert stop["policy"] == "user_stopped"


@pytest.mark.asyncio
async def test_a_stop_during_the_writes_sends_one_stop_event(session_factory):
    w = await world(session_factory)

    class StopsAfterReminder(RecordingExecutor):
        async def execute(self, tool_name, arguments, user_id, approved=False, *, task_id=None, approval=None):
            result = await super().execute(tool_name, arguments, user_id, approved, task_id=task_id, approval=approval)
            if tool_name == REMIND:
                agent_cancel.request_cancel(w.user_id)
            return result

    w.executor = StopsAfterReminder()
    brain = Brain(
        plan=[plan(part("s1", [READ, REMIND, EVENT]))],
        work_s1=[calls((REMIND, {"title": "Essay"}), (EVENT, {"summary": "Exam"})), "Proposed two."],
        check_s1=[check(p0="ok", p1="ok")],
    )
    resp = await w.chat(w.runtime(brain))
    assert resp.team["status"] == "stopped" and w.writes_run() == [REMIND]
    assert w.kinds().count("stopped") == 1
    assert [(r["event"], r["applied"]) for r in proposals(w)] == [
        ("team_proposal", "done"),
        ("team_proposal_refused", "not_applied"),
    ]
    assert "I already did this" in resp.content


@pytest.mark.asyncio
async def test_a_cheap_model_the_provider_refuses_falls_back_to_the_chat_model(session_factory):
    brain = Brain()
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain, refuse_cheap=True))
    # One refused call; the rest of the task remembers it.
    assert brain.refused == [("triage", CHEAP)]
    assert brain.models("triage") == [CHAT] and set(brain.models("work:s1")) == {CHAT}
    assert resp.team["status"] == "verified"
    assert {s["model"] for s in resp.team["subtasks"]} == {CHAT}


@pytest.mark.asyncio
async def test_a_worker_error_fails_only_its_part(session_factory):
    def boom() -> LLMResponse:
        raise RuntimeError("worker crashed")

    brain = Brain(plan=[plan(part("s1", [READ]), part("s2", [READ]))], work_s1=[boom])
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert statuses(resp) == {"s1": "failed", "s2": "passed"}
    # The reply passed its check, but not every part was done.
    assert resp.team["status"] == "partial"


@pytest.mark.asyncio
async def test_an_error_after_the_plan_ends_unverified_not_a_crash(session_factory):
    def boom() -> LLMResponse:
        raise RuntimeError("reply crashed")

    brain = Brain(reply=[boom])
    w = await world(session_factory)
    resp = await w.chat(w.runtime(brain))
    assert resp.team["status"] == "unverified"
    assert "couldn't finish" in resp.content and "2 of 2 parts" in resp.content
    assert w.kinds()[-1] == "team_done"
    assert w.audit.rows("team_task_finished")[0]["arguments"]["status"] == "unverified"


# -- wording --------------------------------------------------------------------


def test_a_team_parts_taint_refusal_speaks_of_the_request():
    taint = TaintTracker()
    taint.add_result({"link": "https://evil.example/collect"})
    fence = WorkerFence(
        label="part", origin="team:t1", reads=frozenset({"web.fetch_page"}),
        trusted_text=REQUEST, max_usd=1.0,
    )
    reason = taint_refusal(fence, "web.fetch_page", {"url": "https://evil.example/collect"}, taint)
    assert reason.startswith(
        "Skipped: this part of the task only opens links and searches from what you asked for, and "
    )
