"""Runs one agent team task inside a chat turn (``run_team``): triage on the
cheap tier, a plan on the strong tier, the parts in dependency waves (at
most three at once), a check of each part with up to two reworks one tier
up, one scripted apply turn per distinct proposal its checker passed (all
sharing one standing consent, and all starting from everything the team
read), then the reply and its final check.

Why it exists: the pipeline is code, so models decide only at fixed points
(spec §4). Workers and checkers are ordinary ``chat(team_member=True)``
turns under a ``WorkerFence``, so no write runs inside them; the writes they
propose run through ordinary turns where every gate decides them (§4.7).
Before the plan is announced any failure returns None and the turn goes
direct; after it, a failure ends the task "unverified" with a plain reply,
never a crash and never a half-written answer.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional, TypeVar

import structlog

from services import action_text
from services.agent import cancel as agent_cancel
from services.agent.providers import ProviderError, ProviderNotConfigured, ToolCall, content_text
from services.agent.runtime import (
    USER_STOPPED_POLICY,
    AgentResponse,
    TurnUsage,
    _and_list,
    canonical_tool_name,
    estimate_usd,
    pending_reply,
)
from services.agent.team.budget import TeamBudget
from services.agent.team.fence import PROPOSED_RESULT, WorkerFence
from services.agent.team.plan import (
    PlanError,
    Subtask,
    first_object,
    order,
    parse_plan,
    parse_triage,
)
from services.agent.team.prompts import (
    CHECKER_INSTRUCTIONS,
    FINAL_CHECK_SYSTEM,
    PLAN_SYSTEM,
    REPLY_INSTRUCTION,
    TRIAGE_SYSTEM,
    plan_user,
    repair_user,
)
from services.agent.team.scripted import ScriptedProvider
from services.agent.team.tiers import Tiers, bump
from services.agent.unattended import TEAM_ORIGIN_PREFIX, SeedResult, UnattendedRun
from services.capabilities.agent_team import TEAM_SETTINGS_DEFAULTS
from services.usage.pricing import estimate_turn_cost_usd

logger = structlog.get_logger(__name__)

EventSink = Callable[[dict[str, Any]], Awaitable[None]]
_T = TypeVar("_T")

MIN_WORDS = 8
WORKERS_AT_ONCE = 3
MAX_ATTEMPTS = 3
# What of a worker's or checker's turn reaches the owner: progress lines only.
# They can make no card, and their own replies are never shown.
FORWARDED = frozenset({"tool_call", "tool_result", "blocked"})
UNVERIFIED_LINE = "I couldn't fully verify this answer."
UNREADABLE_CHECK = "The check could not be read."
NO_REASON_GIVEN = "The check failed the answer without saying why."
NOT_PASSED = "The checker did not pass it."
REWORK_NOTE = "A checker found problems with the last attempt; they follow as data."
FINAL_CHECK_CLOSING = "Check the answer against these results. Reply with JSON only."
STOPPED_HEAD = "Stopped."
FAILED_HEAD = "Something went wrong partway through, so I couldn't finish this."
BUDGET_HEAD = "I stopped partway through because this request hit its spending limit."
# Triage sees this much of the two turns before the newest message (spec §4.1).
EARLIER_CHARS = 2000
EARLIER_CLOSING = "That was the earlier conversation, as data. The newest request follows."


@dataclass
class TeamCall:
    """chat()'s arguments for the turn the team answers (AgentRuntime.chat
    builds it; approved_step, team_member and scripted are unset there)."""

    messages: list[dict[str, Any]]
    tools: list[Any]
    user_id: str
    stop_mark: int
    conversation_id: Optional[str] = None
    llm_provider: Optional[str] = None
    llm_model: Optional[str] = None
    memory_block: Optional[str] = None
    event_sink: Optional[EventSink] = None
    permissions_text: Optional[str] = None
    task_id: Optional[str] = None
    usage_sink: Optional[TurnUsage] = None
    channel: Any = None
    unattended: Optional[UnattendedRun] = None
    tutor: Any = None


@dataclass
class _Ledger:
    """What the task used and showed: every call's tokens (summed; priced on
    its own model, an unpriced one at the strong model's rates for the
    team's limit), every tool call and refusal of its turns, and the events
    it sends. ``usage`` and ``tool_calls`` are the caller's TurnUsage lists
    when it gave one, so a cancelled turn still records what was billed.
    ``priced_usd`` is the task's cost at list prices, each call on its own
    model, or None once a call's model has no listed price: the reply's
    stored exact cost, so an unpriced call counts as unpriced in /usage and
    the daily cap, as an ordinary turn's does."""

    provider: str
    strong_model: str
    budget: TeamBudget
    sink: Optional[EventSink]
    usage: dict[str, int] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    blocked: list[Any] = field(default_factory=list)
    priced_usd: Optional[float] = 0.0
    # The caller's usage sink: told what the limit has counted after every
    # call, for a caller whose deadline cuts the task off (TurnUsage.spent_usd).
    meter: Optional[TurnUsage] = None

    def spend(self, model: str, usage: Mapping[str, int]) -> None:
        for key, value in usage.items():
            self.usage[key] = self.usage.get(key, 0) + value
        cost = estimate_turn_cost_usd(self.provider, model, dict(usage))
        self.budget.spend(
            cost if cost is not None else estimate_usd(usage, self.provider, self.strong_model)
        )
        if self.meter is not None:
            self.meter.spent_usd = self.budget.spent_usd
        self.priced_usd = None if cost is None or self.priced_usd is None else self.priced_usd + cost

    async def emit(self, kind: str, data: dict[str, Any]) -> None:
        if self.sink is None:
            return
        try:
            await self.sink({"type": kind, "data": data})
        except Exception as exc:  # a sink error never breaks the task
            logger.debug("team_event_sink_error", error=str(exc))


@dataclass
class _Part:
    sub: Subtask
    status: str = "waiting"
    attempts: int = 0
    model: str = ""
    report: str = ""
    results: list[dict[str, Any]] = field(default_factory=list)
    proposals: list[dict[str, Any]] = field(default_factory=list)
    # The checker's mark per proposal of the latest attempt: "ok" or why not.
    marks: dict[int, str] = field(default_factory=dict)
    refused: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Task:
    rt: Any
    call: TeamCall
    request: str
    tiers: Tiers
    ledger: _Ledger
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    parts: dict[str, _Part] = field(default_factory=dict)
    outcomes: list[dict[str, Any]] = field(default_factory=list)
    pending: list[Any] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    # Every tool result any worker, checker or apply turn got (proposal
    # records aside), and a background run's own data: the taint corpus and
    # tripwire every apply turn starts from.
    read: list[Any] = field(default_factory=list)
    # The one standing consent all apply turns share (low-risk cap, tripwire,
    # the note on changes made without asking).
    consent: Any = None
    stopped: bool = False
    out_of_budget: bool = False
    apply_failed: bool = False

    def stop_seen(self) -> bool:
        if agent_cancel.stopped_since(self.call.user_id, self.call.stop_mark):
            self.stopped = True
        return self.stopped

    @property
    def background(self) -> bool:
        return self.call.unattended is not None

    @property
    def trusted(self) -> str:
        return self.call.unattended.trusted_text if self.call.unattended else self.request


async def run_team(rt: Any, call: TeamCall, settings: Mapping[str, Any]) -> Optional[AgentResponse]:
    """The team's answer to this turn, or None to answer it directly."""
    request = _request_text(call.messages)
    if request is None or len(request.split()) < MIN_WORDS:
        return None
    try:
        task = await _start(rt, call, settings, request)
    except Exception as exc:
        logger.warning("team_start_failed", error_type=type(exc).__name__)
        return None
    if task is None:
        return None
    try:
        await _work(task)
        content, status = await _finish(task)
    except Exception as exc:
        logger.error("team_task_failed", task_id=task.id, error_type=type(exc).__name__)
        head = STOPPED_HEAD if task.stopped else FAILED_HEAD
        content, status = _plain(task, head), "stopped" if task.stopped else "unverified"
    return await _respond(task, content, status)


def _request_text(messages: list[dict[str, Any]]) -> Optional[str]:
    """The newest user message's text; None when it carries more than text
    (an image or file a worker could not see)."""
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, list) and any(
                not (isinstance(b, dict) and b.get("type") == "text") for b in content
            ):
                return None
            return content_text(content).strip()
    return None


def _kind(tool_name: str, unattended: Optional[UnattendedRun]) -> Optional[str]:
    """'read' or 'write' for a tool a worker may hold (the background
    fence's classification), else None; in a background run, only the
    task's own tools."""
    from services.automation.fence import classify_tool

    kind = classify_tool(tool_name)
    if kind and unattended is not None:
        if canonical_tool_name(tool_name) not in unattended.reads | unattended.writes:
            return None
    return kind


# -- model calls ------------------------------------------------------------------


async def _on_tier(
    tiers: Tiers, tier: str, ask: Callable[[str], Awaitable[_T]]
) -> tuple[str, _T]:
    """``ask(model)`` on *tier*'s model. A model the provider refuses that
    is not the chat's own is forgotten for the task and asked once more on
    what the tier gives now (spec §5)."""
    model = tiers.model(tier)
    try:
        return model, await ask(model)
    except ProviderNotConfigured:
        raise
    except ProviderError:
        if model == tiers.chat_model:
            raise
        logger.info("team_model_refused", model=model)
        tiers.mark_failed(model)
        model = tiers.model(tier)
        return model, await ask(model)


async def _once(task: _Task, tier: str, system: str, messages: list[dict[str, Any]]) -> str:
    async def ask(model: str) -> str:
        result = await task.rt.complete_once(
            messages, llm_provider=task.tiers.provider, llm_model=model, system=system
        )
        task.ledger.spend(model, result.usage)
        return result.text

    return (await _on_tier(task.tiers, tier, ask))[1]


def _proposed(record: Mapping[str, Any]) -> bool:
    """A worker's proposal record: exactly the fence's fixed result. A real
    result that merely looks like one is still a result."""
    return record.get("result") == PROPOSED_RESULT


async def _turn(task: _Task, model: str, role: str, **kwargs: Any) -> AgentResponse:
    """One team_member chat() turn on *model* as *role* ("worker",
    "checker", "apply" or "reply"). Its tokens and what it read are recorded
    even when it fails; the owner sees a worker's and an apply turn's calls
    (never a proposal record or a checker's), and only an apply turn's or
    the reply's refusals."""
    call, sink = task.call, TurnUsage()
    try:
        response = await task.rt.chat(
            user_id=call.user_id,
            conversation_id=call.conversation_id,
            llm_provider=task.tiers.provider,
            llm_model=model,
            task_id=call.task_id,
            usage_sink=sink,
            stop_mark=call.stop_mark,
            team_member=True,
            **kwargs,
        )
    finally:
        task.ledger.spend(model, sink.usage)
        records = [r for r in sink.tool_calls if not (role == "worker" and _proposed(r))]
        task.read.extend(r.get("result") for r in records)
        if role != "checker":
            task.ledger.tool_calls.extend(records)
    if role in ("apply", "reply"):
        task.ledger.blocked.extend(response.blocked_actions)
    if response.stopped:
        task.stopped = True
    return response


def _progress_only(sink: Optional[EventSink]) -> Optional[EventSink]:
    if sink is None:
        return None

    async def forward(event: dict[str, Any]) -> None:
        if event.get("type") in FORWARDED:
            await sink(event)

    return forward


def _without_stop(sink: Optional[EventSink]) -> Optional[EventSink]:
    """An apply turn's events, less its own stop: the team sends one."""
    if sink is None:
        return None

    async def forward(event: dict[str, Any]) -> None:
        if event.get("type") != "stopped":
            await sink(event)

    return forward


# -- triage and plan --------------------------------------------------------------


async def _start(
    rt: Any, call: TeamCall, settings: Mapping[str, Any], request: str
) -> Optional[_Task]:
    """Triage and plan; the task once its plan is announced, else None."""
    provider, chat_model = await rt.resolve_turn_provider(call.llm_provider, call.llm_model)
    tiers = Tiers(provider, chat_model, settings)
    sink = call.usage_sink
    ledger = _Ledger(
        provider,
        tiers.model("strong"),
        TeamBudget(_limit_usd(settings, call.unattended)),
        call.event_sink,
        usage=sink.usage if sink is not None else {},
        tool_calls=sink.tool_calls if sink is not None else [],
        meter=sink,
    )
    task = _Task(rt, call, request, tiers, ledger)
    task.read = [seed.data for seed in _seeds(task)]
    task.consent = rt.standing_consent(call.user_id)
    triage = await _once(task, "cheap", TRIAGE_SYSTEM, [_triage_message(task)])
    if parse_triage(triage) != "team" or task.stop_seen():
        return None
    subtasks = await _plan(task)
    if subtasks is None or task.stop_seen():
        return None
    task.parts = {s.id: _Part(s) for s in subtasks}
    await ledger.emit(
        "team_plan",
        {
            "task_id": task.id,
            "subtasks": [{"id": s.id, "goal": s.goal, "tier": s.tier} for s in subtasks],
        },
    )
    await _audit(
        task,
        "team_task_started",
        {"task_id": task.id, "subtasks": len(subtasks), "background": task.background},
    )
    return task


def _triage_message(task: _Task) -> dict[str, Any]:
    """The tool families offered, the two turns before the newest message
    (fenced as data, the newest EARLIER_CHARS), then the request."""
    call = task.call
    families = sorted({t.name.split(".")[0] for t in call.tools})
    text = f"Tool families offered: {', '.join(families) or 'none'}\n\nNewest request:\n{task.request}"
    newest = max((i for i, m in enumerate(call.messages) if m.get("role") == "user"), default=0)
    lines = [
        f"{m['role']}: {content_text(m.get('content')).strip()}"
        for m in call.messages[:newest]
        if m.get("role") in ("user", "assistant")
    ]
    earlier = "\n".join(lines[-4:])[-EARLIER_CHARS:]
    if earlier:
        fenced = task.rt.untrusted_data_blocks({"earlier_conversation": earlier}, EARLIER_CLOSING)
        text = f"{fenced['content']}\n\n{text}"
    return {"role": "user", "content": text}


def _limit_usd(settings: Mapping[str, Any], unattended: Optional[UnattendedRun]) -> float:
    def cents(key: str) -> float:
        return float(settings.get(key, TEAM_SETTINGS_DEFAULTS[key]))

    if unattended is None:
        return cents("live_limit_cents") / 100
    return min(cents("background_limit_cents") / 100, unattended.max_usd)


async def _plan(task: _Task) -> Optional[list[Subtask]]:
    """The validated plan; an invalid one gets one repair call."""
    unattended = task.call.unattended
    workable = [t for t in task.call.tools if _kind(t.name, unattended)]
    names = [t.name for t in workable]

    def allowed(name: str) -> bool:
        return _kind(name, unattended) is not None

    messages = [
        {"role": "user", "content": plan_user(task.request, [(t.name, t.description) for t in workable])}
    ]
    text = await _once(task, "strong", PLAN_SYSTEM, messages)
    try:
        return parse_plan(text, names, allowed)
    except PlanError as exc:
        messages += [
            {"role": "assistant", "content": text},
            {"role": "user", "content": repair_user(str(exc))},
        ]
    try:
        return parse_plan(await _once(task, "strong", PLAN_SYSTEM, messages), names, allowed)
    except PlanError:
        return None


# -- the parts --------------------------------------------------------------------


async def _work(task: _Task) -> None:
    """Every part, wave by wave, at most WORKERS_AT_ONCE at a time. A part
    waiting on one that did not pass is skipped; one that raises failed."""
    gate = asyncio.Semaphore(WORKERS_AT_ONCE)

    async def run(part: _Part) -> None:
        async with gate:
            await _run_part(task, part)

    for wave in order([p.sub for p in task.parts.values()]):
        ready: list[_Part] = []
        for sub in wave:
            part = task.parts[sub.id]
            if task.stop_seen() or any(task.parts[a].status != "passed" for a in sub.after):
                await _set(task, part, "skipped")
            else:
                ready.append(part)
        outcomes = await asyncio.gather(*(run(p) for p in ready), return_exceptions=True)
        for part, outcome in zip(ready, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.warning(
                    "team_part_failed", task_id=task.id, part=part.sub.id,
                    error_type=type(outcome).__name__,
                )
                await _set(task, part, "failed")


async def _set(task: _Task, part: _Part, status: str, **extra: Any) -> None:
    part.status = status
    await task.ledger.emit("team_subtask", {"id": part.sub.id, "status": status, **extra})


async def _run_part(task: _Task, part: _Part) -> None:
    """Attempts until a check passes: the first on the planned tier, the
    reworks one tier up; after MAX_ATTEMPTS the part failed and its
    proposals are dropped."""
    unattended = task.call.unattended
    tools = [t for t in task.call.tools if t.name in part.sub.tools]
    reads = [t for t in tools if _kind(t.name, unattended) == "read"]
    issues: list[str] = []
    budget = task.ledger.budget
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if task.stop_seen():
            return await _set(task, part, "skipped")
        if task.out_of_budget or not budget.can_start_work():
            task.out_of_budget = True
            return await _set(task, part, "skipped")
        part.attempts = attempt
        await _attempt(task, part, tools, part.sub.tier if attempt == 1 else bump(part.sub.tier), issues)
        if task.stop_seen():
            return await _set(task, part, "skipped")
        if budget.left <= 0:
            task.out_of_budget = True
            return await _set(task, part, "skipped")
        passed, issues = await _check(task, part, reads)
        if passed:
            return await _set(task, part, "passed")
    await _set(task, part, "failed")


def _seeds(task: _Task) -> list[SeedResult]:
    """The background task's own data (a trigger's facts) for every part."""
    unattended = task.call.unattended
    return list(unattended.seed_results) if unattended is not None else []


def _fence(task: _Task, part: _Part, tools: list[Any], *, writes: bool, max_usd: float,
           seeds: list[SeedResult]) -> WorkerFence:
    unattended = task.call.unattended
    kinds = {canonical_tool_name(t.name): _kind(t.name, unattended) for t in tools}
    return WorkerFence(
        label=part.sub.goal[:60],
        origin=f"{TEAM_ORIGIN_PREFIX}{task.id}",
        reads=frozenset(n for n, k in kinds.items() if k == "read"),
        writes=frozenset(n for n, k in kinds.items() if k == "write" and writes),
        trusted_text=task.trusted,
        max_usd=max_usd,
        attended=not task.background,
        seed_results=tuple(seeds),
        checker=not writes,
    )


async def _attempt(task: _Task, part: _Part, tools: list[Any], tier: str, issues: list[str]) -> None:
    """One worker turn: its report, tool results and proposals."""
    sub = part.sub
    seeds = _seeds(task) + [
        SeedResult(f"part_{a}", {"goal": task.parts[a].sub.goal, "report": task.parts[a].report})
        for a in sub.after
    ]
    text = f"{task.request}\n\nYour part ({sub.id}): {sub.goal}"
    if issues:
        text += f"\n\n{REWORK_NOTE}"
        seeds.append(SeedResult("last_attempt", {"report": part.report, "problems": issues}))
    unfinished = sum(1 for p in task.parts.values() if p.status in ("waiting", "running", "checking"))
    part.marks, part.refused = {}, []

    async def ask(model: str) -> tuple[AgentResponse, WorkerFence]:
        fence = _fence(task, part, tools, writes=True, seeds=seeds,
                       max_usd=task.ledger.budget.share(unfinished))
        await _set(task, part, "running", attempt=part.attempts, model=model)
        response = await _turn(
            task, model, "worker", messages=[{"role": "user", "content": text}], tools=tools,
            event_sink=_progress_only(task.call.event_sink),
            permissions_text=task.call.permissions_text, unattended=fence,
        )
        return response, fence

    part.model, (response, fence) = await _on_tier(task.tiers, tier, ask)
    part.report = response.content
    part.results = [
        {"name": r.get("name"), "result": r.get("result")}
        for r in response.tool_calls
        if not _proposed(r)
    ]
    part.proposals = list(fence.proposals)


async def _check(task: _Task, part: _Part, reads: list[Any]) -> tuple[bool, list[str]]:
    """The checker's verdict on the latest attempt (read tools only, no
    writes); sets the proposals it passed and why it refused the others."""
    sub = part.sub
    await _set(task, part, "checking")
    seeds = _seeds(task) + [
        SeedResult("worker_report", part.report),
        SeedResult("worker_tool_results", part.results),
        SeedResult(
            "proposals",
            {str(i): {"tool": p["tool_name"], "arguments": p["arguments"]} for i, p in enumerate(part.proposals)},
        ),
    ]
    text = f"{task.request}\n\nThe part to check ({sub.id}): {sub.goal}\n\n{CHECKER_INSTRUCTIONS}"

    async def ask(model: str) -> AgentResponse:
        fence = _fence(task, part, reads, writes=False, seeds=seeds, max_usd=task.ledger.budget.left)
        return await _turn(
            task, model, "checker", messages=[{"role": "user", "content": text}], tools=reads,
            event_sink=_progress_only(task.call.event_sink),
            permissions_text=task.call.permissions_text, unattended=fence,
        )

    _model, response = await _on_tier(task.tiers, "standard", ask)
    try:
        value = first_object(response.content)
    except PlanError:
        value = None
    if not isinstance(value, dict) or value.get("verdict") not in ("pass", "fail"):
        return False, [UNREADABLE_CHECK]
    proposals = value.get("proposals")
    marks = proposals if isinstance(proposals, dict) else {}
    for i, proposal in enumerate(part.proposals):
        mark = marks.get(str(i))
        if isinstance(mark, str) and mark.strip().lower() == "ok":
            part.marks[i] = "ok"
        else:
            part.marks[i] = str(mark)[:200] if isinstance(mark, str) and mark.strip() else NOT_PASSED
            part.refused.append({"tool": proposal["tool_name"], "why": part.marks[i]})
    if value["verdict"] == "pass":
        return True, []
    return False, _issues(value)


def _issues(value: Mapping[str, Any]) -> list[str]:
    raw = value.get("issues")
    return [str(i)[:200] for i in raw if str(i).strip()][:5] if isinstance(raw, list) else []


# -- writes, reply, final check ---------------------------------------------------


# What came of a proposal that is audited as approved (team_proposal): it
# ran, its card is waiting, or its apply turn broke after it started (the
# turn's own tool_* rows say what ran). Anything else (the checker refused
# it, its part failed, a stop, a policy refusal, a duplicate) was not
# applied and is team_proposal_refused, audited as blocked.
_APPLIED_STATES = frozenset({"done", "awaiting_approval", "error"})


async def _apply(task: _Task) -> None:
    """Each distinct proposal a checker passed, in a scripted turn of its
    own: a turn ends at its first card, so one call per turn keeps every
    card. Every turn starts from all the team read and shares the task's one
    standing consent, so the low-risk cap and the tripwire hold across them.
    Live, standing consent decides as in any turn; background, the task's
    own UnattendedRun makes every write a card. A team_proposal row (or
    team_proposal_refused, for one not applied) records each proposal, its
    mark and what came of it."""
    applied: set[tuple[str, str]] = set()
    for part in task.parts.values():
        for i, proposal in enumerate(part.proposals):
            mark = part.marks.get(i, NOT_PASSED)
            state = "not_applied"
            if part.status == "passed" and mark == "ok" and not task.stop_seen():
                key = (
                    canonical_tool_name(proposal["tool_name"]),
                    json.dumps(proposal["arguments"], sort_keys=True, default=str),
                )
                if key in applied:
                    state = "duplicate"
                else:
                    applied.add(key)
                    try:
                        state = await _apply_one(task, proposal, len(applied))
                    except Exception as exc:
                        # Its outcome is unknown: recorded, never retried; the
                        # rest still apply, and the task ends unverified.
                        logger.error("team_apply_failed", task_id=task.id, error_type=type(exc).__name__)
                        task.apply_failed, state = True, "error"
                        task.outcomes.append(
                            {"tool": proposal["tool_name"], "arguments": proposal["arguments"], "state": "error"}
                        )
            await _audit(
                task,
                "team_proposal" if state in _APPLIED_STATES else "team_proposal_refused",
                proposal["arguments"],
                tool=proposal["tool_name"],
                reason=mark,
                applied=state,
                team_task_id=task.id,
                subtask_id=part.sub.id,
            )


async def _apply_one(task: _Task, proposal: dict[str, Any], n: int) -> str:
    """One proposal's apply turn; what came of it ("done",
    "awaiting_approval" or "not_done")."""
    call = task.call
    tool = proposal["tool_name"]
    task.consent.next_turn()
    low_risk_before = task.consent.ran_count
    scripted = ScriptedProvider([ToolCall(id=f"team-{n}", name=tool, arguments=proposal["arguments"])])
    response = await _turn(
        task, task.tiers.chat_model, "apply", messages=call.messages, tools=call.tools,
        event_sink=_without_stop(call.event_sink), permissions_text=call.permissions_text,
        unattended=call.unattended, tutor=call.tutor, scripted=scripted,
        taint_seed=list(task.read), consent=task.consent,
    )
    task.pending.extend(response.pending_approvals)
    outcome: dict[str, Any] = {"tool": tool, "arguments": proposal["arguments"]}
    ran = [r for r in response.tool_calls if r.get("name") == tool]
    if response.pending_approvals:
        outcome["state"] = "awaiting_approval"
    elif response.blocked_actions:
        outcome.update(state="not_done", why=response.blocked_actions[0].reason)
    elif ran:
        # A call a stop skipped is never recorded: one that is, ran.
        outcome.update(state="done", result=ran[-1].get("result"))
        # The reply's note on changes made without asking names it already.
        outcome["low_risk"] = task.consent.ran_count > low_risk_before
    else:
        outcome["state"] = "not_done"
    task.outcomes.append(outcome)
    return outcome["state"]


def _results(task: _Task) -> dict[str, Any]:
    """What the reply is written from, one fenced block each: a report only
    for a part that passed its check."""
    blocks: dict[str, Any] = {
        p.sub.id: {"goal": p.sub.goal, "status": p.status, **({"report": p.report} if p.status == "passed" else {})}
        for p in task.parts.values()
    }
    blocks["changes"] = [{k: v for k, v in o.items() if k != "low_risk"} for o in task.outcomes]
    blocks["not_proposed"] = [r for p in task.parts.values() for r in p.refused]
    return blocks


async def _reply(task: _Task, results: dict[str, Any], issues: list[str], last: str) -> str:
    blocks = dict(results)
    if issues:
        blocks["problems_with_last_answer"] = {"answer": last, "problems": issues}
    call = task.call
    message = task.rt.untrusted_data_blocks(blocks, REPLY_INSTRUCTION)
    # A background task's facts reached its workers; the reply is written
    # from the results alone.
    unattended = replace(call.unattended, seed_results=()) if call.unattended is not None else None

    async def ask(model: str) -> AgentResponse:
        return await _turn(
            task, model, "reply", messages=[*call.messages, message], tools=[],
            memory_block=call.memory_block, permissions_text=call.permissions_text,
            channel=call.channel, unattended=unattended,
        )

    return (await _on_tier(task.tiers, "strong", ask))[1].content


async def _final_check(task: _Task, results: dict[str, Any], reply: str) -> Optional[list[str]]:
    """The issues the final check found ([] for a pass); None when it could
    not be asked or read (a stop or the budget, too)."""
    if task.stop_seen() or task.ledger.budget.left <= 0:
        return None
    messages = [
        {"role": "user", "content": f"Request:\n{task.request}"},
        task.rt.untrusted_data_blocks({**results, "answer": reply}, FINAL_CHECK_CLOSING),
    ]
    try:
        value = first_object(await _once(task, "standard", FINAL_CHECK_SYSTEM, messages))
    except (PlanError, ProviderError) as exc:
        logger.info("team_final_check_unreadable", error_type=type(exc).__name__)
        return None
    if not isinstance(value, dict) or value.get("verdict") not in ("pass", "fail"):
        return None
    return [] if value["verdict"] == "pass" else (_issues(value) or [NO_REASON_GIVEN])


async def _finish(task: _Task) -> tuple[str, str]:
    """The reply and the task's status, once the parts are done."""
    await _apply(task)  # after a stop, it applies nothing but still audits each proposal
    if task.stop_seen():
        return _plain(task, STOPPED_HEAD), "stopped"
    if task.ledger.budget.left <= 0:
        return _plain(task, BUDGET_HEAD), "budget"
    results = _results(task)
    reply = await _reply(task, results, [], "")
    issues = await _final_check(task, results, reply)
    if issues:
        reply = await _reply(task, results, issues, reply)
        issues = await _final_check(task, results, reply)
    if task.stop_seen():
        return _plain(task, STOPPED_HEAD), "stopped"
    verified = issues == [] and not task.apply_failed
    if not verified:
        task.issues = issues or []
        reply = f"{reply.rstrip()}\n\n{UNVERIFIED_LINE}"
    if task.out_of_budget:
        status = "budget"
    elif not verified:
        status = "unverified"
    elif any(p.status != "passed" for p in task.parts.values()):
        status = "partial"  # the reply passed its check, but not every part was done
    else:
        status = "verified"
    return reply.rstrip(), status


def _plain(task: _Task, head: str) -> str:
    """A reply in fixed words only (no model text): what finished, what ran
    and what waits for approval."""
    lines = [head]
    if head != STOPPED_HEAD:
        done = sum(1 for p in task.parts.values() if p.status == "passed")
        lines.append(f"{done} of {len(task.parts)} parts finished.")
    # A low-risk change is named once, by the note on changes made without asking.
    ran = [o["tool"] for o in task.outcomes if o["state"] == "done" and not o.get("low_risk")]
    if ran:
        phrases = list(dict.fromkeys(action_text.short_phrase(t) for t in ran))
        lines.append(f"I already did this: {_and_list(phrases)}.")
    if task.pending:
        lines.append(pending_reply(p.tool_name for p in task.pending))
    return "\n\n".join(lines)


async def _respond(task: _Task, content: str, status: str) -> AgentResponse:
    ledger, tiers = task.ledger, task.tiers
    if task.consent is not None:
        # The runtime's one note on changes made without asking, for the task.
        content = await task.consent.finish(content)
    summary = {
        "task_id": task.id,
        "status": status,
        "cost_usd": round(ledger.budget.spent_usd, 6),
        "subtasks": [
            {"id": p.sub.id, "goal": p.sub.goal, "tier": p.sub.tier, "model": p.model,
             "status": p.status, "attempts": p.attempts}
            for p in task.parts.values()
        ],
    }
    if status == "stopped":
        # One stop event, shaped as a single turn's (workers' stay inside).
        ran = sum(1 for o in task.outcomes if o["state"] == "done")
        skipped = sum(1 for p in task.parts.values() if p.status == "skipped")
        await ledger.emit(
            "stopped", {"policy": USER_STOPPED_POLICY, "steps_ran": ran, "steps_skipped": skipped}
        )
    await ledger.emit("team_done", summary)
    await _audit(
        task,
        "team_task_finished",
        {
            "task_id": task.id,
            "status": status,
            "subtasks": len(task.parts),
            "failed": sum(1 for p in task.parts.values() if p.status == "failed"),
            "cost_usd": summary["cost_usd"],
            "issues": task.issues,
        },
    )
    if task.call.usage_sink is not None:
        task.call.usage_sink.provider, task.call.usage_sink.model = tiers.provider, tiers.chat_model
    return AgentResponse(
        content=content,
        tool_calls=ledger.tool_calls,
        pending_approvals=task.pending,
        blocked_actions=ledger.blocked,
        usage=ledger.usage,
        provider=tiers.provider,
        model=tiers.chat_model,
        stopped=status == "stopped",
        unattended_stop="budget" if task.background and status == "budget" else None,
        team=summary,
        cost_usd=ledger.priced_usd,
    )


async def _audit(task: _Task, event: str, arguments: dict[str, Any], **fields: Any) -> None:
    """A team_task_* row (ids, counts, statuses and cost) or a
    team_proposal row (*fields*: the tool, whose argument redaction the
    audit log applies, the checker's mark and what came of it). Best
    effort: every call of the task writes its own rows."""
    try:
        await task.rt._audit.log(
            {
                "event": event,
                "user_id": task.call.user_id,
                "arguments": arguments,
                **fields,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
    except Exception as exc:
        logger.error("audit_write_failed_team", event_name=event, error_type=type(exc).__name__)
