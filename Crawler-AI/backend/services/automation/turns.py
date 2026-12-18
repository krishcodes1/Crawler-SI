"""Runs one unattended agent turn end to end: the budget checks (the tasks'
rolling budget, then the person's daily AI budget), the run's own
conversation and message, the fenced tools, ``runtime.chat`` with the
``UnattendedRun`` contract under a deadline, and the stored reply.

Why it exists: api/routes/agent.build_unattended_runner wires this with the
chat pipeline's own pieces (``_build_tools_and_memory``, ``_usage_columns``)
and hangs it on ``app.state.unattended_runner``; the schedule and trigger
sweepers call it through the ``UnattendedRunner`` protocol, and the errand
sweeper calls its twin from ``errand_runner`` (the errand budgets, its own
ledger sums, one run at a time). A run gets no memory block, a fresh history
(only its own message), no chat channel (so no weekly app approval), no MCP
tools, at most two runs per process at once, and the owner's /stop ends it
at a step boundary like any turn (``runtime.chat`` runs under
``agent_cancel.watching``). The outcome names the cards a run parked and the
browser result that ended it, if one did (``stopped_on``).

A scheduled or trigger run asks the provider's cheap model (backlog B6), not
the chat model: the scheduled_tasks ``background_model`` setting when the
owner named one, else the agent team's tier table (``Tiers``, with the
owner's agent_team ``cheap_model``). A cheap model the provider could not
serve (unreachable, 404, 408, 429, 5xx) before any tool call was recorded
or any token billed is given up for the chat model, once; these runs never
use model failover. An errand drives the browser, so it keeps the chat
model.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

import structlog
from sqlalchemy import select

from services import activity
from services.agent import cancel as agent_cancel
from services.agent.team.tiers import Tiers
from services.agent.unattended import ERRAND_ORIGIN_PREFIX, UNATTENDED_TASK_PREFIX, UnattendedRun
from services.automation.conversations import add_message, ensure_conversation
from services.automation.fence import ALWAYS_READS, build_fence
from services.automation.ledger import AutomationLedger
from services.automation.runner import (
    QUIET_OK,
    BudgetState,
    UnattendedOutcome,
    UnattendedRequest,
    is_quiet_ok,
)

logger = structlog.get_logger(__name__)

MAX_CONCURRENT_RUNS = 2
# What a run's reply says when there is no answer to show. It becomes the
# body of the chat message and the web conversation's reply, so it is the
# owner's words, never a provider's error. _STOPPED_REPLY is the same text
# api/routes/agent.py stores for a stopped chat turn.
_STOPPED_REPLY = "[Stopped before the reply was finished.]"
_TIMED_OUT_REPLY = "[This took too long, so I stopped it.]"
_FAILED_REPLY = "[I couldn't finish this because your AI service had a problem.]"
_NOT_CONFIGURED_REPLY = "[I couldn't do this because no AI service is set up for your account.]"
_NOT_READY_REPLY = "[I couldn't do this because I wasn't fully started yet.]"
_INACTIVE_REPLY = "[I didn't do this because your account is turned off.]"

# (user, db, conversation) -> the turn context (_build_tools_and_memory).
BuildContext = Callable[[Any, Any, Any], Awaitable[Any]]
UsageColumns = Callable[[Optional[dict[str, Any]], Optional[str], Optional[str]], dict[str, Any]]
SettingsSource = Callable[[], Awaitable[dict[str, Any]]]


def run_message(label: str, when_local: str, prompt: str, origin: str = "") -> str:
    """The run's own user message: the only history the turn gets. A
    trigger's run says it fired (its items follow as untrusted data)."""
    if origin.startswith("trigger:"):
        return f'Trigger "{label}" fired at {when_local}:\n\n{prompt}'
    if origin.startswith(ERRAND_ORIGIN_PREFIX):
        return f'Errand "{label}", started {when_local}:\n\n{prompt}'
    return f'Scheduled task "{label}", run for {when_local}:\n\n{prompt}'


# The keys of a browser result that ended a run which the outcome keeps
# (``UnattendedOutcome.stopped_on``): what happened and where, never page text.
_STOP_KEYS = ("cap", "site_refused", "finish_link", "url")
_NEEDS_KEYS = ("kind", "url")


def stopped_on(tool_calls: Any) -> Optional[dict[str, Any]]:
    """The browser result that ended a run (a page that needs the owner, a
    site that turned the browser away, a browser cap; the same results
    runtime.turn_ending_reply ends a turn on), cut to its facts, or None."""
    for record in reversed(tool_calls if isinstance(tool_calls, list) else []):
        if not isinstance(record, dict) or not str(record.get("name", "")).startswith("browser."):
            continue
        result = record.get("result")
        if not isinstance(result, dict):
            continue
        needs = result.get("needs_human")
        if isinstance(needs, dict):
            return {"needs_human": {k: needs[k] for k in _NEEDS_KEYS if isinstance(needs.get(k), str)}}
        if result.get("cap") or result.get("site_refused"):
            return {k: result[k] for k in _STOP_KEYS if k in result}
    return None


class UnattendedTurnRunner:
    """The ``UnattendedRunner`` for this process.

    ``runtime`` answers the AgentRuntime (read per run: tests and the app
    swap it); ``build_context`` builds a turn's tools and permissions block;
    ``usage_columns`` maps usage onto the Message columns; ``settings``
    answers the scheduled_tasks capability settings (the shared budgets and
    the background model); ``team_settings`` the agent_team settings (its
    ``cheap_model``), None reading as none."""

    def __init__(
        self,
        *,
        runtime: Callable[[], Any],
        session_factory: Callable[[], Any],
        build_context: BuildContext,
        usage_columns: UsageColumns,
        settings: SettingsSource,
        team_settings: Optional[SettingsSource] = None,
        ledger: Optional[AutomationLedger] = None,
        max_concurrent: int = MAX_CONCURRENT_RUNS,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._runtime = runtime
        self._session_factory = session_factory
        self._build_context = build_context
        self._usage_columns = usage_columns
        self._settings = settings
        self._team_settings = team_settings
        self._ledger = ledger or AutomationLedger(session_factory, clock=clock)
        self._slots = asyncio.Semaphore(max_concurrent)
        self._clock = clock

    def errand_runner(self, settings: SettingsSource) -> "UnattendedTurnRunner":
        """This runner's twin for errand runs: the same turn pipeline, with
        *settings* answering the errand budgets (errand_runs), a ledger that
        sums only errand runs, and one run at a time."""
        return UnattendedTurnRunner(
            runtime=self._runtime,
            session_factory=self._session_factory,
            build_context=self._build_context,
            usage_columns=self._usage_columns,
            settings=settings,
            ledger=AutomationLedger(self._session_factory, clock=self._clock, errands=True),
            max_concurrent=1,
            clock=self._clock,
        )

    def heartbeat_runner(self, settings: SettingsSource) -> "UnattendedTurnRunner":
        """This runner's twin for the heartbeat: *settings* answer its own
        budget, a ledger that sums only heartbeat runs, one run at a time."""
        return UnattendedTurnRunner(
            runtime=self._runtime,
            session_factory=self._session_factory,
            build_context=self._build_context,
            usage_columns=self._usage_columns,
            settings=settings,
            ledger=AutomationLedger(self._session_factory, clock=self._clock, heartbeat=True),
            max_concurrent=1,
            clock=self._clock,
        )

    async def _caps(self) -> tuple[float, float, int]:
        """(per-run USD, per-day USD, runs per day) from the owner's
        settings; the defaults when they cannot be read."""
        from services.capabilities.scheduled_tasks import SCHEDULE_SETTINGS_DEFAULTS as defaults

        values = await _read(self._settings)
        run = values.get("run_cap_cents", defaults["run_cap_cents"])
        day = values.get("day_cap_cents", defaults["day_cap_cents"])
        runs = values.get("runs_per_day", defaults["runs_per_day"])
        return float(run) / 100, float(day) / 100, int(runs)

    async def _background_model(self, provider: str, chat_model: str) -> str:
        """The model a scheduled or trigger run asks: the owner's
        background_model exactly, else the provider's cheap model (an
        Ollama install keeps its own model; Tiers decides)."""
        chosen = str((await _read(self._settings)).get("background_model") or "").strip()
        if chosen:
            return chosen
        return Tiers(provider, chat_model, await _read(self._team_settings)).model("cheap")

    async def budget_left(self, user_id: str, *, exclude_run_id: Optional[str] = None) -> BudgetState:
        """What is left of *user_id*'s rolling 24-hour unattended budget.
        ``exclude_run_id`` leaves out the ledger row of the run being
        checked: the caller opens it ("running") before the run, and a run
        must not count against its own budget."""
        _run_cap, day_cap, runs_cap = await self._caps()
        spent, runs = await self._ledger.spent_today(user_id, exclude=exclude_run_id)
        return BudgetState(usd_left=round(day_cap - spent, 6), runs_left=runs_cap - runs)

    async def run(self, request: UnattendedRequest) -> UnattendedOutcome:
        """Run *request* once a slot is free. The wait for a slot is bounded
        by ``request.queue_wait_s`` and is not part of the run's own
        deadline; a run that gets no slot in time is "skipped_busy" (it did
        not run, so it is no failure)."""
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=max(request.queue_wait_s, 0.0))
        except asyncio.TimeoutError:
            logger.info("unattended_run_no_slot", run_id=request.run_id)
            return UnattendedOutcome(status="skipped_busy", run_id=request.run_id)
        try:
            with activity.run(request.user_id, request.origin, request.label) as work:
                outcome = await self._run(request)
                activity.run_done(work, outcome.status)
                return outcome
        finally:
            self._slots.release()

    async def _run(self, req: UnattendedRequest) -> UnattendedOutcome:
        from models.user import User

        run_cap, _day, _runs = await self._caps()
        max_usd = req.max_usd if req.max_usd is not None else run_cap
        budget = await self.budget_left(req.user_id, exclude_run_id=req.run_id)
        if budget.exhausted:
            return UnattendedOutcome(status="skipped_budget", run_id=req.run_id, budget_usd=max_usd)
        runtime = self._runtime()
        if runtime is None:
            return UnattendedOutcome(status="failed", reply=_NOT_READY_REPLY, run_id=req.run_id)
        # The person's daily AI budget (daily_spend_cap), before the run
        # writes its conversation or message: a skipped run leaves nothing
        # behind but its notice (the reply) and the audit row.
        reached = getattr(runtime, "daily_budget_reached", None)
        daily = await reached(req.user_id) if callable(reached) else None
        if daily is not None:
            from services.usage.budget import skip_text

            return UnattendedOutcome(
                status="skipped_daily_budget", reply=skip_text(daily), run_id=req.run_id, budget_usd=max_usd
            )
        # shortcut: a run still in flight shows cost 0 in the ledger, so the
        # MAX_CONCURRENT_RUNS slots can overshoot the day cap by one run cap
        # (5 of 25 cents by default); reserve run_cap per "running" row if the
        # caps or the slots grow, after adding a reaper for crashed rows.
        max_usd = min(max_usd, max(budget.usd_left, 0.0))
        owner = uuid.UUID(req.user_id)
        run_id = req.run_id or str(uuid.uuid4())
        when_local = self._clock().strftime("%Y-%m-%d %H:%M UTC")
        async with self._session_factory() as db:
            user = (await db.execute(select(User).where(User.id == owner))).scalar_one_or_none()
            if user is None or not user.is_active:
                return UnattendedOutcome(status="failed", reply=_INACTIVE_REPLY, run_id=run_id)
            if user.timezone:
                when_local = _local_now(self._clock(), user.timezone) or when_local
            conversation = await ensure_conversation(
                db, owner, req.conversation_id, req.conversation_title or req.label, req.origin
            )
            content = run_message(req.label, when_local, req.prompt, req.origin)
            asked = await add_message(db, conversation, "user", content)
            asked_id = asked.id
            ctx = await self._build_context(user, db, conversation)
            run = UnattendedRun(
                label=req.label,
                origin=req.origin,
                reads=frozenset(req.reads) | ALWAYS_READS,
                writes=frozenset(req.writes),
                connector_id=req.connector_id,
                trusted_text=req.prompt,
                max_usd=max_usd,
                max_rounds=req.max_rounds,
                card_ttl_minutes=req.card_ttl_minutes,
                seed_results=tuple(req.seed_results),
                direct=req.direct,
            )
            fenced, missing = build_fence(list(ctx.tools), run)
            conversation_id = conversation.id
            provider, model = user.llm_provider, user.llm_model
            permissions_text = ctx.permissions_text
            # The run's conversation's tutor mode (None while the capability
            # is off): an owner's account or course lock applies to a run
            # nobody is watching too (top10:tutor_mode).
            tutor = getattr(ctx, "tutor", None)
            await db.commit()

        from services.agent.failover import key_refused, provider_trouble
        from services.agent.providers import ProviderError, ProviderNotConfigured
        from services.agent.runtime import TurnUsage, estimate_usd

        stop_mark = agent_cancel.mark(req.user_id)
        turn = TurnUsage()

        async def turn_on(pair: tuple[Any, Any]) -> Any:
            return await runtime.chat(
                messages=[{"role": "user", "content": content}],
                tools=fenced,
                user_id=req.user_id,
                conversation_id=str(conversation_id),
                llm_provider=pair[0],
                llm_model=pair[1],
                memory_block=None,
                permissions_text=permissions_text,
                task_id=f"{UNATTENDED_TASK_PREFIX}{run_id}",
                usage_sink=turn,
                stop_mark=stop_mark,
                channel=None,
                unattended=run,
                **({"tutor": tutor} if tutor is not None else {}),
            )

        async def run_turn() -> Any:
            nonlocal turn
            chat_pair: tuple[Any, Any] = (provider, model)
            run_pair = chat_pair
            if not req.origin.startswith(ERRAND_ORIGIN_PREFIX):
                # Inside the deadline and the error handling below: an
                # install with no usable provider is a not_configured run.
                chat_pair = await runtime.resolve_turn_provider(provider, model)
                run_pair = (chat_pair[0], await self._background_model(*chat_pair))
            try:
                return await turn_on(run_pair)
            except ProviderNotConfigured:
                raise
            except ProviderError as exc:
                # The cheap model failed. Asked again on the chat model only
                # when the provider could not serve it (unreachable, a 404
                # for the model, 408, 429, 5xx: nothing was produced) and
                # nothing ran or was billed before, so no tool call runs
                # twice; within the same deadline. Not after a refused key
                # (the chat model shares it), nor an error raised after the
                # call was billed (an output limit, a safety stop, a blank
                # reply), when what the model did can't be known.
                retry = provider_trouble(exc) and not key_refused(exc)
                if not retry or run_pair == chat_pair or turn.tool_calls or turn.usage:
                    raise
                logger.info(
                    "background_model_failed", run_id=run_id, model=run_pair[1], error_type=type(exc).__name__
                )
                turn = TurnUsage()
                return await turn_on(chat_pair)

        status, reply, response = "ok", "", None
        try:
            response = await asyncio.wait_for(run_turn(), timeout=req.deadline_s)
        except asyncio.TimeoutError:
            status, reply = "timed_out", _TIMED_OUT_REPLY
        except ProviderNotConfigured:
            status, reply = "not_configured", _NOT_CONFIGURED_REPLY
        except ProviderError as exc:
            logger.warning("unattended_run_provider_error", run_id=run_id, error_type=type(exc).__name__)
            status, reply = "failed", _FAILED_REPLY
        except asyncio.CancelledError:
            await self._store(conversation_id, _STOPPED_REPLY, turn, None, tutor=tutor)
            raise
        except Exception as exc:
            logger.error("unattended_run_failed", run_id=run_id, error_type=type(exc).__name__)
            status, reply = "failed", _FAILED_REPLY

        cards = 0
        card_ids: tuple[str, ...] = ()
        blocked: tuple[str, ...] = ()
        if response is not None:
            reply = response.content
            cards = len(response.pending_approvals)
            card_ids = tuple(p.action_id for p in response.pending_approvals)
            blocked = tuple(
                dict.fromkeys(
                    b.tool_name
                    for b in response.blocked_actions
                    if b.policy in ("unattended_fence", "unattended_taint")
                )
            )
            if response.stopped:
                status = "stopped"
            elif response.unattended_stop == "budget":
                status = "over_budget"
            elif response.unattended_stop == "daily_budget":
                # The turn's own check (the backstop: the limit was reached
                # after the check above) refused it before any model call.
                status = "skipped_daily_budget"
            elif cards:
                status = "card_parked"
        usage = dict(response.usage if response is not None else turn.usage)
        used_provider = (response.provider if response is not None else turn.provider) or ""
        used_model = (response.model if response is not None else turn.model) or ""
        served = (response.served_model if response is not None else turn.served_model) or None
        # A team run (services/agent/team) prices each call on its own model;
        # its summed usage priced on the chat model would overstate the run.
        # The budgets count what the team's own limit counted (an unpriced
        # call at the highest listed rates), which its exact cost leaves out.
        team = getattr(response, "team", None) if response is not None else None
        exact = getattr(response, "cost_usd", None) if response is not None else None
        budgeted = team.get("cost_usd") if isinstance(team, dict) else exact
        if response is None and turn.spent_usd is not None and not used_model:
            # A team run cut off by the deadline or an error: it has tokens
            # but named no model yet, and tokens with no model are priced at
            # the highest listed rates (on 2026-12-18 a $1.20 heartbeat run
            # was recorded as $9.02 and used up the heartbeat's day). Count
            # what the team's own limit had counted. With a model named, the
            # team had handed the turn back to the direct loop, whose tokens
            # the team's count leaves out: those runs keep the estimate below.
            budgeted = turn.spent_usd
        if isinstance(budgeted, (int, float)) and not isinstance(budgeted, bool):
            cost = float(budgeted)
        else:
            cost = estimate_usd(usage, used_provider, used_model, served) if usage else 0.0
        quiet = req.quiet and status == "ok" and not cards and is_quiet_ok(reply)
        if quiet:
            # A heartbeat with nothing to report leaves no trace in the
            # chat (the ledger and the audit log still hold the run).
            await self._drop_message(asked_id)
            message_id = None
        else:
            message_id = await self._store(conversation_id, reply, turn, response, tutor=tutor)
        return UnattendedOutcome(
            status=status,
            # A quiet reply's reasoning (before </think>) goes nowhere.
            reply=QUIET_OK if quiet else reply,
            cards=cards,
            unavailable=tuple(missing),
            usage=usage,
            cost_usd=cost,
            conversation_id=str(conversation_id),
            message_id=message_id,
            run_id=run_id,
            provider=used_provider,
            model=used_model,
            blocked=blocked,
            budget_usd=max_usd,
            card_ids=card_ids,
            stopped_on=stopped_on(response.tool_calls) if response is not None else None,
            quiet=quiet,
        )

    async def _drop_message(self, message_id: Any) -> None:
        from models.conversation import Message

        try:
            async with self._session_factory() as db:
                row = await db.get(Message, message_id)
                if row is not None:
                    await db.delete(row)
                    await db.commit()
        except Exception as exc:
            logger.warning("unattended_quiet_drop_failed", error_type=type(exc).__name__)

    async def _store(
        self, conversation_id: Any, reply: str, turn: Any, response: Any, *, tutor: Any = None
    ) -> Optional[str]:
        """Persist the run's assistant row with its usage (and the tool
        calls it recorded), and the conversation's tutor mode when the run
        changed it (a course lock it engaged); best effort, logged by type."""
        from models.conversation import Conversation
        from services.agent.runtime import redact_binary_for_model

        source = response if response is not None else turn
        try:
            async with self._session_factory() as db:
                conversation = await db.get(Conversation, conversation_id)
                if conversation is None:
                    return None
                if tutor is not None:
                    from services.tutor.service import persist_tutor_state

                    await persist_tutor_state(db, conversation, tutor)
                calls = response.tool_calls if response is not None else turn.tool_calls
                message = await add_message(
                    db,
                    conversation,
                    "assistant",
                    reply or "(No reply.)",
                    tool_calls=redact_binary_for_model(calls) or None,
                    # A team run's exact cost (each call on its own model).
                    cost_usd=getattr(response, "cost_usd", None),
                    **self._usage_columns(dict(source.usage), source.provider or None, source.model or None),
                )
                message_id = str(message.id)
                await db.commit()
            return message_id
        except Exception as exc:
            logger.error("unattended_reply_not_stored", error_type=type(exc).__name__)
            return None


async def _read(source: Optional[SettingsSource]) -> dict[str, Any]:
    """A settings source's values; {} when there is none or it cannot be read."""
    if source is None:
        return {}
    try:
        return dict(await source())
    except Exception as exc:
        logger.warning("unattended_settings_unreadable", error_type=type(exc).__name__)
        return {}


def _local_now(now: datetime, zone: str) -> Optional[str]:
    from services.scheduler.timezones import parse_zone

    tz, _err = parse_zone(zone)
    if tz is None:
        return None
    local = now.astimezone(tz)
    return f"{local:%a %Y-%m-%d %H:%M} ({zone})"
