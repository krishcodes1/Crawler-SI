"""Runs one agent team task inside a chat turn (``run_team``): triage on the
cheap tier, a plan on the strong tier, the parts in dependency waves (at
most three at once), a check of each part with up to two reworks one tier
up, one scripted apply turn per proposal its checker passed, then the reply
and its final check.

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
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional, TypeVar

import structlog

from services import action_text
from services.agent import cancel as agent_cancel
from services.agent.providers import ProviderError, ProviderNotConfigured, ToolCall, content_text
from services.agent.runtime import (
    AgentResponse,
    TurnUsage,
    _and_list,
    canonical_tool_name,
    estimate_usd,
    pending_reply,
)
from services.agent.team.budget import TeamBudget
from services.agent.team.fence import WorkerFence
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
from services.agent.team.scripted import DONE, ScriptedProvider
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
NOT_PASSED = "The checker did not pass it."
REWORK_NOTE = "A checker found problems with the last attempt; they follow as data."
FINAL_CHECK_CLOSING = "Check the answer against these results. Reply with JSON only."
STOPPED_HEAD = "Stopped."
FAILED_HEAD = "Something went wrong partway through, so I couldn't finish this."
BUDGET_HEAD = "I stopped partway through because this request hit its spending limit."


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
    its own model, an unpriced one at the strong model's rates), every tool
    call and refusal of its turns, and the events it sends. ``usage`` and
    ``tool_calls`` are the caller's TurnUsage lists when it gave one, so a
    cancelled turn still records what was billed."""

    provider: str
    strong_model: str
    budget: TeamBudget
    sink: Optional[EventSink]
    usage: dict[str, int] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    blocked: list[Any] = field(default_factory=list)

    def spend(self, model: str, usage: Mapping[str, int]) -> None:
        for key, value in usage.items():
            self.usage[key] = self.usage.get(key, 0) + value
        cost = estimate_turn_cost_usd(self.provider, model, dict(usage))
        self.budget.spend(
            cost if cost is not None else estimate_usd(usage, self.provider, self.strong_model)
        )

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
    passed: list[dict[str, Any]] = field(default_factory=list)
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
    stopped: bool = False
    out_of_budget: bool = False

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


async def _turn(task: _Task, model: str, **kwargs: Any) -> AgentResponse:
    """One team_member chat() turn on *model*; its tokens and tool calls
    are recorded even when it fails."""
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
        task.ledger.tool_calls.extend(sink.tool_calls)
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
    )
    task = _Task(rt, call, request, tiers, ledger)
    triage = await _once(task, "cheap", TRIAGE_SYSTEM, [{"role": "user", "content": request}])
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


def _limit_usd(settings: Mapping[str, Any], unattended: Optional[UnattendedRun]) -> float:
    def cents(key: str) -> float:
        return float(settings.get(key, TEAM_SETTINGS_DEFAULTS[key]))

    if unattended is None:
        return cents("live_limit_cents") / 100
    return min(cents("background_limit_cents") / 100, unattended.max_usd)


async def _plan(task: _Task) -> Optional[list[Subtask]]:
    """The validated plan; an invalid one gets one repair call."""
    workable = [t for t in task.call.tools if _kind(t.name, task.call.unattended)]
    names = [t.name for t in workable]
    messages = [
        {"role": "user", "content": plan_user(task.request, [(t.name, t.description) for t in workable])}
    ]
    text = await _once(task, "strong", PLAN_SYSTEM, messages)
    try:
        return parse_plan(text, names, lambda _name: True)
    except PlanError as exc:
        messages += [
            {"role": "assistant", "content": text},
            {"role": "user", "content": repair_user(str(exc))},
        ]
    try:
        return parse_plan(await _once(task, "strong", PLAN_SYSTEM, messages), names, lambda _name: True)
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
                part.passed = []
                await _set(task, part, "failed")


async def _set(task: _Task, part: _Part, status: str) -> None:
    part.status = status
    await task.ledger.emit("team_subtask", {"id": part.sub.id, "status": status})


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

    async def ask(model: str) -> tuple[AgentResponse, WorkerFence]:
        fence = _fence(task, part, tools, writes=True, seeds=seeds,
                       max_usd=task.ledger.budget.share(unfinished))
        part.status = "running"
        await task.ledger.emit(
            "team_subtask", {"id": sub.id, "status": "running", "attempt": part.attempts, "model": model}
        )
        response = await _turn(
            task, model, messages=[{"role": "user", "content": text}], tools=tools,
            event_sink=_progress_only(task.call.event_sink),
            permissions_text=task.call.permissions_text, unattended=fence,
        )
        return response, fence

    part.model, (response, fence) = await _on_tier(task.tiers, tier, ask)
    part.report = response.content
    part.results = [{"name": r.get("name"), "result": r.get("result")} for r in response.tool_calls]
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
            task, model, messages=[{"role": "user", "content": text}], tools=reads,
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
    marks = value.get("proposals") if isinstance(value.get("proposals"), dict) else {}
    part.passed, part.refused = [], []
    for i, proposal in enumerate(part.proposals):
        mark = marks.get(str(i))
        if isinstance(mark, str) and mark.strip().lower() == "ok":
            part.passed.append(proposal)
        else:
            why = str(mark)[:200] if isinstance(mark, str) and mark.strip() else NOT_PASSED
            part.refused.append({"tool": proposal["tool_name"], "why": why})
    if value["verdict"] == "pass":
        return True, []
    part.passed = []
    return False, _issues(value)


def _issues(value: Mapping[str, Any]) -> list[str]:
    raw = value.get("issues")
    return [str(i)[:200] for i in raw if str(i).strip()][:5] if isinstance(raw, list) else []


# -- writes, reply, final check ---------------------------------------------------


async def _apply(task: _Task) -> None:
    """Each proposal a checker passed, in a scripted turn of its own: a
    turn ends at its first card, so one call per turn keeps every card.
    Live, standing consent decides as in any turn; background, the task's
    own UnattendedRun makes every write a card."""
    call = task.call
    seed: list[Any] = [p.report for p in task.parts.values()]
    seed += [r["result"] for p in task.parts.values() for r in p.results]
    passed = [p for part in task.parts.values() if part.status == "passed" for p in part.passed]
    for i, proposal in enumerate(passed):
        if task.stop_seen():
            return
        tool = proposal["tool_name"]
        scripted = ScriptedProvider([ToolCall(id=f"team-{i}", name=tool, arguments=proposal["arguments"])])
        response = await _turn(
            task, task.tiers.chat_model, messages=call.messages, tools=call.tools,
            event_sink=call.event_sink, permissions_text=call.permissions_text,
            unattended=call.unattended, tutor=call.tutor, scripted=scripted, taint_seed=seed,
        )
        task.pending.extend(response.pending_approvals)
        outcome: dict[str, Any] = {"tool": tool, "arguments": proposal["arguments"]}
        ran = [r for r in response.tool_calls if r.get("name") == tool]
        if response.pending_approvals:
            outcome["state"] = "awaiting_approval"
        elif response.blocked_actions:
            outcome.update(state="not_done", why=response.blocked_actions[0].reason)
        elif ran and not response.stopped:
            outcome.update(state="done", result=ran[-1].get("result"))
        else:
            outcome["state"] = "not_done"
        # The runtime's own line for a change made without asking.
        note = response.content.strip()
        if note.startswith(DONE) and note != DONE:
            outcome["note"] = note.removeprefix(DONE).strip()
        task.outcomes.append(outcome)


def _results(task: _Task) -> dict[str, Any]:
    """What the reply is written from, one fenced block each: a report only
    for a part that passed its check."""
    blocks: dict[str, Any] = {
        p.sub.id: {"goal": p.sub.goal, "status": p.status, **({"report": p.report} if p.status == "passed" else {})}
        for p in task.parts.values()
    }
    blocks["changes"] = [{k: v for k, v in o.items() if k != "note"} for o in task.outcomes]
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
            task, model, messages=[*call.messages, message], tools=[],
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
    return [] if value["verdict"] == "pass" else (_issues(value) or [UNREADABLE_CHECK])


async def _finish(task: _Task) -> tuple[str, str]:
    """The reply and the task's status, once the parts are done."""
    if not task.stop_seen():
        await _apply(task)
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
    verified = issues == []
    if not verified:
        task.issues = issues or []
        reply = f"{reply.rstrip()}\n\n{UNVERIFIED_LINE}"
    status = "budget" if task.out_of_budget else "verified" if verified else "unverified"
    notes = [o["note"] for o in task.outcomes if o.get("note")]
    return "\n\n".join([reply.rstrip(), *notes]), status


def _plain(task: _Task, head: str) -> str:
    """A reply in fixed words only (no model text): what finished, what ran
    and what waits for approval."""
    lines = [head]
    if head != STOPPED_HEAD:
        done = sum(1 for p in task.parts.values() if p.status == "passed")
        lines.append(f"{done} of {len(task.parts)} parts finished.")
    ran = [o["tool"] for o in task.outcomes if o["state"] == "done"]
    if ran:
        phrases = list(dict.fromkeys(action_text.short_phrase(t) for t in ran))
        lines.append(f"I already did this: {_and_list(phrases)}.")
    if task.pending:
        lines.append(pending_reply(p.tool_name for p in task.pending))
    return "\n\n".join(lines)


async def _respond(task: _Task, content: str, status: str) -> AgentResponse:
    ledger, tiers = task.ledger, task.tiers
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
        team=summary,
        cost_usd=ledger.budget.spent_usd,
    )


async def _audit(task: _Task, event: str, arguments: dict[str, Any]) -> None:
    """A team_task_* row (ids, counts, statuses and cost). Best effort:
    every call of the task writes its own rows."""
    try:
        await task.rt._audit.log(
            {
                "event": event,
                "user_id": task.call.user_id,
                "arguments": arguments,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
    except Exception as exc:
        logger.error("audit_write_failed_team", event_name=event, error_type=type(exc).__name__)
