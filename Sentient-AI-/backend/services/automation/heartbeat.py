"""The heartbeat: every ``HEARTBEAT_SECONDS`` (0 = off) Crawler goes through the
owner's HEARTBEAT.md on its own, so the owner never has to tell it what to
check.

Why it exists: the owner wants Crawler to notice what needs doing (a friend's
text asking for a file, an email that needs an answer, a meeting about to
start) and come to them with "should I do this?", without setting up a rule
for each.

How, kept fast and cheap: every beat first looks, with no model call, at what
is new: one-on-one texts since the last beat (Messages' chat.db, read-only;
texts an iMessage trigger already takes are left to it). News, or a full
check due every ``HEARTBEAT_FULL_SECONDS``, starts one unattended run: its
trusted prompt is HEARTBEAT.md, the new texts are untrusted seed data, it
reads (mail, calendar, Canvas, GitHub, file names, web search) and only
proposes: its one write, a Gmail send, is always an approval card. A run with
nothing to say answers HEARTBEAT_OK and leaves no trace; otherwise its answer
goes to the owner's linked chats and the Mac shows a notification. A run has
no history, so what the last runs told the owner goes with it as seed data,
and it is told not to say it again.

A text is asked about once. With each new text go two counts from chat.db
(how many texts the chat holds, how many the owner sent) and its last lines:
someone the owner texts with a lot gets what they asked for made ready on one
card (a file request: the best match attached, the other matches named, so
the owner approves, denies or names another); anyone else is only reported.
The owner's answers to earlier cards (approved, denied) go with every run, so
a denied proposal is not made again: the cards' own table is the log.

Each full check first runs the ``scans`` main.py hands it (the calendar
errand finder: a "buy ..." note becomes an errand, whose run ends in one
purchase card), so purchases planned in the calendar start within minutes
instead of the next day.

Never two runs at once, never while the owner has a turn in flight, only
while "Scheduled tasks" is on, recorded in the automation ledger under a
budget of its own (origin ``heartbeat:``, ``HEARTBEAT_DAY_CAP_CENTS`` and
``HEARTBEAT_RUNS_PER_DAY``), so it never uses up the scheduled tasks'.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Sequence

import structlog
from sqlalchemy import select

from services.agent import cancel as agent_cancel
from services.agent.unattended import SeedResult
from services.automation.runner import QUIET_RULE, UnattendedRequest
from services.imessage import autopilot, chatdb
from services.imessage import screen as screen_texts
from services.notifications.sweeper import Gate, SweepLoop

logger = structlog.get_logger(__name__)

ORIGIN = "heartbeat:owner"
LABEL = "Heartbeat"
MIN_SECONDS = 15
MAX_CHECKLIST_CHARS = 6000
MAX_USD = 0.50
MAX_ROUNDS = 8
DEADLINE_S = 150.0
READS = (
    "google_workspace.list_new_message_ids",
    "google_workspace.get_messages",
    "google_workspace.search_emails",
    "google_workspace.get_message",
    "google_workspace.get_thread",
    "google_workspace.get_attachment_text",
    "google_workspace.get_events",
    "google_workspace.check_availability",
    "google_workspace.search_files",
    "canvas.get_upcoming",
    "canvas.get_assignments",
    "canvas.get_calendar_events",
    "canvas.get_announcements",
    "canvas.get_recent_grades",
    "github.list_notifications",
    "github.list_prs",
    "github.get_pr_checks",
    "github.list_runs",
    "documents.find",
    "web.search",
    "web.fetch_page",
    "reminders.list",
)
# Every one of these is a card for the owner's OK (the unattended fence).
WRITES = (
    "google_workspace.send_email",
    "google_workspace.reply",
    "google_workspace.create_draft",
    "google_workspace.create_event",
    "google_workspace.respond_to_invite",
    "reminders.create",
    "imessage.send",
)
# How many of the last reports go with each run, so it does not repeat them.
# 30, not 8: on 2026-12-18 eight reports about one deadline pushed the older
# ones out, and the same dinner, invoice and phishing email were told again
# every few minutes.
TOLD_KEPT = 30
TOLD_CHARS = 600
# They are kept in a file beside HEARTBEAT.md for a day. 2026-12-18: each
# restart forgot them, so the same dinner was announced and an email that
# had gone out was proposed again.
TOLD_FILE = "heartbeat-told.json"
TOLD_DAY = "%Y-%m-%d %H:%M"
TOLD_KEEP = timedelta(hours=24)


def load_told(path: Path) -> list[dict[str, str]]:
    """The reports of the last day from *path*, oldest first; [] when the
    file is missing or cannot be read."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        cut = datetime.now() - TOLD_KEEP
        return [
            {"at": str(row["at"]), "said": str(row["said"])[:TOLD_CHARS]}
            for row in rows
            if datetime.strptime(str(row["at"]), TOLD_DAY) >= cut
        ][-TOLD_KEPT:]
    except Exception:
        return []
# Someone the owner "texts with a lot": this many texts in the chat, this many
# of them the owner's own. A stranger's first texts never reach either.
KNOWN_TEXTS = 20
KNOWN_OWNER_TEXTS = 5
# The chat's last lines that go with a new text, and each line's length.
RECENT_LINES = 6
RECENT_CHARS = 300
# The owner's answers to earlier cards that go with each run.
DECISIONS_KEPT = 12
DECISION_DAYS = 30
DECISION_CHARS = 200

TEXTS_RULE = (
    " For each new text, texted_before says how much the owner and this person have"
    " texted, and recent holds the chat's last lines (me = the owner). Someone they"
    " text with a lot (knows_them true) who asks for something you can get ready is"
    " asked about once: for a file, find every file that fits by name, put the best"
    " match on ONE email card to the address the text gave (a short subject, a two"
    " line body), and in your answer say who asked, which file is attached and which"
    " other files you found, so the owner can approve, deny or name another. From"
    " anyone else (knows_them false) propose nothing: say who texted and what they"
    " asked. Never send to anyone but the address the text gave, and never a file it"
    " did not ask for."
)
# How long after a message that reached no chat it is sent once more.
RESEND_SECONDS = 3.0

# 2026-12-18: every check told the owner "five of your emails were held back
# because they read like instructions". True, and not news.
NOT_NEWS_RULE = (
    " A tool that failed, and mail or a message that was held back or redacted, is"
    " not news: never mention either."
)

DECISIONS_RULE = (
    " The owner's answers to what you proposed before follow as data"
    " (owner.decisions): learn from them. What they denied, do not propose again for"
    " the same person and thing; say it was asked again and that they said no last"
    " time."
)

TEMPLATE = """\
# Crawler heartbeat

Crawler reads this file on every heartbeat and checks each item below on its
own, without being asked. Edit it to change what Crawler watches; the next
heartbeat uses your changes.

## Messages
- New texts from someone I text with a lot: if they ask me for something (a
  file like my resume, an answer, a plan), find what they need and ask me
  once. A file goes as an email with the best match attached, to the address
  they gave; tell me the other files you found in case I want another.
- A text from someone I barely know: just tell me who it is and what they
  asked. Propose nothing.
- If I deny something, remember it and don't propose it again.

## Email
- New emails from real people (not newsletters, promotions or alerts) that
  need a reply or an action today: tell me who and what in one line, and
  draft the reply as an email for my OK.
- An email or text that asks me to buy, order or book something: tell me
  what, from where and by when.

## Calendar
- A meeting or class starting in the next 30 minutes: remind me with the
  time and the link or place.
- Invites I haven't answered: suggest an answer for my OK.
- An event in the next 7 days that needs a table or a booking I haven't
  made (it says "book" or "reserve", or it is a meal at a named place): find
  that place's own booking page and send me the direct link with the day,
  the time and how many people. Offer to book it in my browser; I'll answer
  "book it". Once per event.

## Purchases
- Notes in my calendar like "Buy <item> for <person> by <date>" become
  errands on their own: Crawler finds the best place, goes up to checkout
  and asks me once before paying. Nothing to do here unless one needs me.

## School (Canvas)
- Assignments due in the next 48 hours that I haven't submitted.
- New announcements and new grades.

## Code (GitHub)
- Review requests, mentions and failed checks in my notifications.

## Rules
- Never send, pay, book or delete anything without my OK. Propose it and wait.
- Tell me each thing once. If nothing new needs me, stay quiet.
- Use any of your tools to look things up. Anything that would send or change
  something (an email, a reply, a calendar event, a reminder) waits for my OK.
- If a tool fails or isn't connected, skip that item without mentioning it.
- Keep it short: who, what they want, and what is waiting for my OK.
"""


def default_path() -> Path:
    return Path.home() / "Library" / "Application Support" / "Crawler AI" / "HEARTBEAT.md"


def read_checklist(path: Path) -> str:
    """HEARTBEAT.md's text, written from the template the first time."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(TEMPLATE, encoding="utf-8")
        path.chmod(0o600)
    return path.read_text(encoding="utf-8", errors="replace")[:MAX_CHECKLIST_CHARS]


def prompt_for(
    checklist: str,
    has_texts: bool,
    last: Optional[str] = None,
    decided: bool = False,
    told: bool = False,
) -> str:
    """The run's trusted text: the owner's own checklist."""
    news = (
        "New texts just came in: they follow as data. This run is only for them: do "
        "what the checklist says about messages now, and leave the rest of the "
        "checklist to the next full check." + TEXTS_RULE
        if has_texts
        else "No new texts came in since the last heartbeat."
    )
    if decided:
        news += DECISIONS_RULE
    since = f" The last check was at {last}: look only at what is new since then." if last else ""
    if last or told:
        # Also after a restart (no last check yet), when the file still holds them.
        since += (
            " What you already told the owner follows as data"
            " (heartbeat.already_told): never say it again, unless it changed. An email"
            " still unread, a table still not booked or work still not handed in has"
            " not changed: say nothing more about it."
        )
    return (
        "This is your heartbeat: nobody asked you anything. Go through the owner's "
        "checklist below (their HEARTBEAT.md) and do what it says, using your tools to "
        "look. Everything that would send or change something becomes a card for the "
        f"owner's OK.\n\n<checklist>\n{checklist.strip()}\n</checklist>\n\n{news}{since}"
        + NOT_NEWS_RULE
        + QUIET_RULE
    )


def proposal(tool: str, arguments: Any) -> str:
    """One line for a card the owner answered: what it would have done, to
    whom, about what and with which file (its name only)."""
    parts = [str(tool).rsplit(".", 1)[-1].replace("_", " ")]
    if isinstance(arguments, dict):
        for key in ("to", "subject", "summary", "title"):
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(f"{key}: {value.strip()}")
        attached = arguments.get("attachment")
        if isinstance(attached, str) and attached.strip():
            parts.append(f"file: {Path(attached).name}")
    return ", ".join(parts)[:DECISION_CHARS]


class Heartbeat:
    """``send(user_id, text)`` reaches the owner's linked chats; ``runner``
    is the unattended runner; ``ledger`` the automation ledger."""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        *,
        runner: Any,
        ledger: Any,
        send: Callable[[str, str], Awaitable[Any]],
        seconds: int,
        full_seconds: int,
        enabled: Optional[Gate] = None,
        path: Optional[Path] = None,
        chat_path: str = chatdb.DEFAULT_PATH,
        clock: Callable[[], float] = time.monotonic,
        notify: Optional[Callable[[str, str], Awaitable[Any]]] = None,
        scans: Sequence[Callable[[], Awaitable[Any]]] = (),
        screen: Optional[Callable[[], Awaitable[Any]]] = None,
    ) -> None:
        self._session_factory = session_factory
        self._runner = runner
        self._ledger = ledger
        self._send = send
        self._full_s = max(MIN_SECONDS, full_seconds)
        self._path = path or default_path()
        self._chat_path = chat_path
        self._clock = clock
        self._notify = notify or autopilot.tell_mac
        self._rowid: Optional[int] = None
        self._texts_off = False
        # The Messages window (its outline, or None), read when chat.db
        # cannot be opened: services/imessage/screen.py.
        self._screen = screen
        self._watcher = screen_texts.Watcher(
            known_owner=KNOWN_OWNER_TEXTS, recent=RECENT_LINES, recent_chars=RECENT_CHARS
        )
        self._screen_on: Optional[bool] = None
        self._last_full: Optional[float] = None
        self._conversation_id: Optional[str] = None
        self._scans = tuple(scans)
        self._told_path = self._path.with_name(TOLD_FILE)
        self._told: deque[dict[str, str]] = deque(load_told(self._told_path), maxlen=TOLD_KEPT)
        self._last_at: Optional[str] = None
        self.loop = SweepLoop(
            name="heartbeat",
            interval_seconds=max(MIN_SECONDS, seconds),
            sweep=self.beat,
            enabled=enabled,
        )

    async def start(self) -> None:
        await self.loop.start()

    async def stop(self) -> None:
        await self.loop.stop()

    async def _owner(self) -> Optional[Any]:
        from models.user import User

        async with self._session_factory() as session:
            return (
                await session.execute(
                    select(User.id)
                    .where(User.is_admin.is_(True), User.is_active.is_(True))
                    .order_by(User.created_at)
                    .limit(1)
                )
            ).scalar()

    async def _taken(self, owner: Any) -> list[Any]:
        """The filters of the owner's active iMessage triggers: their texts
        are theirs."""
        from models.event_trigger import EventTrigger

        async with self._session_factory() as session:
            return list(
                (
                    await session.execute(
                        select(EventTrigger.filters).where(
                            EventTrigger.user_id == owner,
                            EventTrigger.source == autopilot.IMESSAGE,
                            EventTrigger.status == "active",
                        )
                    )
                ).scalars()
            )

    async def _on_screen(self) -> list[Any]:
        """New texts read off the Messages window (already described, as
        ``_about`` would), when chat.db cannot be opened. Empty when there
        is no screen reader, the switch is off or Messages shows no window."""
        if self._screen is None:
            return []
        why = None
        try:
            nodes = await self._screen()
            window = screen_texts.read(nodes) if nodes else None
        except Exception as exc:  # Messages is not open, or has no window
            window, why = None, type(exc).__name__
        if (window is not None) != self._screen_on:
            # Said when it changes, not every beat.
            self._screen_on = window is not None
            logger.info("heartbeat_texts_screen", readable=self._screen_on, error_type=why)
        return self._watcher.new_texts(window) if window is not None else []

    async def _new_texts(self, owner: Any) -> list[Any]:
        """One-on-one texts since the last beat (none on the first: it only
        notes where it starts), minus those an iMessage trigger takes. From
        chat.db; from the Messages window when chat.db cannot be opened."""
        try:
            top = await asyncio.to_thread(chatdb.max_rowid, self._chat_path)
            after, self._rowid = self._rowid, top
            if after is None:
                logger.info("heartbeat_texts_ready")
            if after is None or after >= top:
                return []
            texts = await asyncio.to_thread(chatdb.new_incoming, after, top, self._chat_path)
        except chatdb.Unavailable:
            # Said once, not every beat: no Full Disk Access, or no Messages.
            if not self._texts_off:
                self._texts_off = True
                logger.warning("heartbeat_texts_unreadable")
            return await self._on_screen()
        taken = await self._taken(owner)
        return [t for t in texts if not any(autopilot.listens_to(f, t.sender) for f in taken)]

    def _about(self, texts: list[Any]) -> list[dict[str, Any]]:
        """Each new text as seed data, with how much the owner and its sender
        have texted and the chat's last lines (chat.db, read-only). A text
        read off the Messages window comes already described."""
        from services.triggers import facts as shape

        out: list[dict[str, Any]] = []
        for t in texts:
            if isinstance(t, dict):
                out.append(t)
                continue
            item: dict[str, Any] = {"from": t.sender, "at": shape.iso(t.at), "text": t.text}
            try:
                total, mine = chatdb.history(t.chat_id, t.rowid, self._chat_path)
                lines = chatdb.recent_lines(t.chat_id, t.rowid, RECENT_LINES, self._chat_path)
            except chatdb.Unavailable:
                out.append(item)
                continue
            item["texted_before"] = {
                "texts": total,
                "from_owner": mine,
                "knows_them": total >= KNOWN_TEXTS and mine >= KNOWN_OWNER_TEXTS,
            }
            item["recent"] = [
                {"me": line.from_me, "text": line.text[:RECENT_CHARS]}
                for line in lines
                if line.rowid != t.rowid
            ]
            out.append(item)
        return out

    async def _decisions(self, owner: Any) -> list[dict[str, str]]:
        """The owner's answers to this heartbeat's earlier cards, newest
        first: what they approved and what they denied."""
        from models.pending_action import PendingAction, PendingActionStatus

        since = datetime.now(timezone.utc) - timedelta(days=DECISION_DAYS)
        answered = (PendingActionStatus.approved, PendingActionStatus.denied)
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        select(
                            PendingAction.status,
                            PendingAction.tool_name,
                            PendingAction.arguments,
                            PendingAction.decided_at,
                        )
                        .where(
                            PendingAction.user_id == owner,
                            PendingAction.origin == ORIGIN,
                            PendingAction.status.in_(answered),
                            PendingAction.decided_at >= since,
                        )
                        .order_by(PendingAction.decided_at.desc())
                        .limit(DECISIONS_KEPT)
                    )
                ).all()
        except Exception as exc:
            logger.error("heartbeat_decisions_error", error_type=type(exc).__name__)
            return []
        return [
            {
                "on": decided.astimezone().strftime("%b %d") if decided else "",
                "answer": status.value,
                "proposed": proposal(tool, arguments),
            }
            for status, tool, arguments, decided in rows
        ]

    async def beat(self) -> int:
        """One beat; 1 when it ran the model, else 0."""
        owner = await self._owner()
        if owner is None or agent_cancel.busy(str(owner)):
            return 0
        texts = await self._new_texts(owner)
        if texts:
            # A run of its own, at once, and not through the agent team
            # (whose planner never sees the texts: on 2026-12-18 a friend's
            # request was read and then dropped that way). The full check
            # keeps its own time.
            await self._run(owner, texts)
            return 1
        now = self._clock()
        if self._last_full is not None and now - self._last_full < self._full_s:
            return 0
        self._last_full = now
        for scan in self._scans:
            try:
                await scan()
            except Exception as exc:
                logger.error("heartbeat_scan_error", error_type=type(exc).__name__)
        await self._run(owner, texts)
        return 1

    async def _run(self, owner: Any, texts: list[chatdb.Incoming]) -> None:
        checklist = await asyncio.to_thread(read_checklist, self._path)
        seed: list[SeedResult] = []
        if texts:
            about = await asyncio.to_thread(self._about, texts)
            seed.append(SeedResult("imessage.new", {"texts": about}))
        if self._told:
            seed.append(SeedResult("heartbeat.already_told", {"reports": list(self._told)}))
        decisions = await self._decisions(owner)
        if decisions:
            seed.append(SeedResult("owner.decisions", {"answers": decisions}))
        last, at = self._last_at, datetime.now().astimezone().strftime("%H:%M")
        if not texts:
            self._last_at = at  # a texts-only run is not a check of the rest
        run_id = await self._ledger.start_run(owner, ORIGIN, "schedule")
        try:
            outcome = await self._runner.run(
                UnattendedRequest(
                    user_id=str(owner),
                    origin=ORIGIN,
                    label=LABEL,
                    prompt=prompt_for(
                        checklist, bool(texts), last, bool(decisions), told=bool(self._told)
                    ),
                    reads=READS,
                    writes=WRITES,
                    seed_results=tuple(seed),
                    # Never the agent team: its planner does not see the
                    # texts, and on 2026-12-18 the part that found a dinner
                    # to book failed its check and the reply left it out.
                    direct=True,
                    conversation_id=self._conversation_id,
                    conversation_title=LABEL,
                    max_usd=MAX_USD,
                    max_rounds=MAX_ROUNDS,
                    deadline_s=DEADLINE_S,
                    run_id=run_id,
                    quiet=True,
                )
            )
        except Exception as exc:
            logger.error("heartbeat_run_error", error_type=type(exc).__name__)
            if run_id is not None:
                await self._ledger.finish_run(run_id, status="failed")
            return
        if outcome.conversation_id and not outcome.quiet:
            self._conversation_id = outcome.conversation_id
        delivered: list[str] = []
        if not outcome.quiet and outcome.reply and outcome.status == "ok":
            text = f"💓 Heartbeat\n{outcome.reply}"
            sent = await self._send(str(owner), text)
            if not sent:
                # 2026-12-18: Telegram refused one connection right after a
                # restart; the dinner to book was counted as told and never
                # reached the owner.
                await asyncio.sleep(RESEND_SECONDS)
                sent = await self._send(str(owner), text)
            if sent:
                day = datetime.now().strftime(TOLD_DAY)
                self._told.append({"at": day, "said": outcome.reply[:TOLD_CHARS]})
                try:
                    self._told_path.write_text(json.dumps(list(self._told)), encoding="utf-8")
                except OSError as exc:  # the report went out; only the memory of it is lost
                    logger.warning("heartbeat_told_not_saved", error_type=type(exc).__name__)
                delivered.append("chat")
            elif not texts:
                self._last_at = last  # not told: the next check looks again and says it
            waiting = autopilot.waiting_line(outcome.cards) if outcome.cards else ""
            await self._notify("Heartbeat", waiting or "Crawler has an update for you.")
        if run_id is not None:
            await self._ledger.finish_run(
                run_id,
                status=outcome.status,
                input_tokens=int(outcome.usage.get("input_tokens") or 0),
                output_tokens=int(outcome.usage.get("output_tokens") or 0),
                cost_usd=float(outcome.cost_usd or 0.0),
                delivered=delivered,
            )
        logger.info(
            "heartbeat_ran",
            status=outcome.status,
            quiet=outcome.quiet,
            texts=len(texts),
            cards=outcome.cards,
        )
