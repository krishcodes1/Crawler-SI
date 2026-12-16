"""What Crawler is doing right now, per user, for the on-screen buddy and the
app's status chip (GET /api/activity/now).

Why it exists: background work (trigger checks, scheduled runs, the text
autopilot) used to be invisible whenever it found nothing, so the owner could
not tell whether Crawler was alive at all. Each producer reports here with one
call: a turn or run while it works (``working``), the step it is on
(``on_event``, the plain lines of services/notifications/progress.py), quiet
one-liners (``note``: 'Checked your email for "Dinner": nothing new') and a
stop (``stopped``). ``summary`` turns that, the waiting cards and what is
being watched into one state and one sentence. Watching nothing is said out
loud ("Not watching anything", with the one-click "Watch my email" action),
so an idle Crawler never looks like a broken one.

In memory, per process (one uvicorn worker, like services.agent.cancel): a
restart clears it. No database writes; a note is an O(1) append to a bounded
deque. Only fixed sentences, the owner's own labels and progress lines go in,
never message text, email contents, a URL's path, keys or tokens.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Mapping, Optional

from services.notifications.progress import phrase_for

RECENT_MAX = 50
RECENT_SHOWN = 10
LABEL_MAX = 60
# How long the buddy reads "paused" after the owner pressed Stop.
STOP_SHOWS_FOR = timedelta(minutes=2)
IDLE_HEADLINE = "Not watching anything"
STOPPED_HEADLINE = "Stopped, as you asked"
# What the buddy offers while nothing is watched: the Connectors page opens
# at its "Watch my email" card.
WATCH_EMAIL_ACTION = {"label": "Watch my email", "href": "/connectors?watch=email"}

def _now() -> datetime:
    """The clock (a test seam)."""
    return datetime.now(timezone.utc)


# Where a trigger source looks, for sentences (the connector's own app name
# would need a lookup; services.triggers.sources.source_app has it for the
# watching list).
_PLACES = {
    "email.new": "your email",
    "calendar.starting_soon": "your calendar",
    "files.new_in_folder": "your files",
    "canvas.announcement": "Canvas",
    "canvas.assignment": "Canvas",
    "canvas.grade": "Canvas",
    "page.changed": "a watched page",
    "imessage.received": "Messages",
}


@dataclass(eq=False)
class Work:
    """One turn or run in progress: what it is doing, the step it is on and
    the line it leaves in the recent list when it ends (None: no line)."""

    doing: str
    done: Optional[str] = None
    step: Optional[str] = None
    # What the closing line names (a run: 'Trigger "Dinner"').
    subject: str = ""


@dataclass
class _Log:
    recent: deque[tuple[datetime, str]] = field(default_factory=lambda: deque(maxlen=RECENT_MAX))
    work: list[Work] = field(default_factory=list)
    stopped_at: Optional[datetime] = None


_users: dict[str, _Log] = {}


def _log(user_id: Any) -> _Log:
    return _users.setdefault(str(user_id), _Log())


def clip(label: Any) -> str:
    """An owner's label, one line and short enough for a status pill."""
    text = " ".join(str(label or "").split())
    return text if len(text) <= LABEL_MAX else text[: LABEL_MAX - 1] + "…"


def note(user_id: Any, text: str) -> None:
    """A quiet line for the recent list."""
    _log(user_id).recent.append((_now(), text))


@contextmanager
def working(
    user_id: Any, doing: str, done: Optional[str] = None, *, announce: bool = False, subject: str = ""
) -> Iterator[Work]:
    """Mark *user_id* busy with *doing* for the block. *announce* also notes
    it as it starts; *done* (which the block may change on the yielded
    Work) is noted when it ends normally, a "didn't finish" line otherwise."""
    log = _log(user_id)
    work = Work(doing, done, subject=subject)
    log.work.append(work)
    if announce:
        note(user_id, doing)
    try:
        yield work
    except BaseException:
        work.done = f"Didn't finish: {doing[:1].lower()}{doing[1:]}"
        raise
    finally:
        log.work.remove(work)
        if work.done:
            note(user_id, work.done)


def turn(user_id: Any, channel: Any = None, *, background: bool = False, resumed: bool = False) -> Any:
    """``working`` for a chat turn (runtime.chat). A background turn (an
    unattended run, a team member) is already covered by its runner."""
    if background:
        return nullcontext()
    where = "Telegram message" if getattr(channel, "kind", None) == "telegram" else "message"
    if resumed:
        return working(user_id, "Carrying on after your OK", "Carried on after your OK")
    return working(user_id, f"Answering your {where}", f"Answered your {where}")


def run(user_id: Any, origin: str, label: str) -> Any:
    """``working`` for one unattended run (services/automation/turns.py),
    worded by where it came from; ``run_done`` rewords its closing line."""
    name = f'"{clip(label)}"'
    if origin.startswith("errand:autopilot:"):
        subject, doing, done = f"Autopilot {name}", f"Answering a message for {name}", f"Answered a message for {name}"
    elif origin.startswith("trigger:"):
        subject, doing, done = f"Trigger {name}", f"Trigger {name} started a task", f"Trigger {name} finished its task"
    elif origin.startswith("errand:"):
        subject, doing, done = f"Errand {name}", f"Running the errand {name}", f"Finished the errand {name}"
    else:
        subject, doing, done = name, f"Running {name}", f"Finished {name}"
    return working(user_id, doing, done, announce=True, subject=subject)


_RUN_ENDINGS = {
    "card_parked": "is waiting for your OK",
    "failed": "didn't finish",
    "timed_out": "took too long, so it stopped",
    "not_configured": "didn't run: no AI service is set up",
    "over_budget": "stopped at its budget",
    "stopped": "was stopped",
}


def run_done(work: Work, status: str) -> None:
    """Reword a run's closing line for an outcome other than "ok"."""
    ending = _RUN_ENDINGS.get(status) or ("was skipped" if status.startswith("skipped") else None)
    if ending:
        work.done = f"{work.subject} {ending}"


def on_event(user_id: Any, event: Mapping[str, Any]) -> None:
    """The runtime's event for a step: the newest work's current step."""
    phrase = phrase_for(event)
    log = _users.get(str(user_id))
    if phrase and log is not None and log.work:
        log.work[-1].step = phrase


def stopped(user_id: Any) -> None:
    """The owner pressed Stop (web button, Telegram /stop)."""
    _log(user_id).stopped_at = _now()
    note(user_id, "You asked me to stop")


def ago(moment: Optional[datetime]) -> str:
    """ "12 s ago", "3 min ago", "2 h ago", "4 d ago" (""  for no time)."""
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    seconds = max(0, int((_now() - moment).total_seconds()))
    if seconds < 60:
        return f"{seconds} s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def place(source: str) -> str:
    return _PLACES.get(source, "an app")


def checking(source: str, label: str) -> str:
    return f'Checking {place(source)} for "{clip(label)}"'


def checked(source: str, label: str, queued: int, baseline: bool) -> str:
    """The line a trigger check leaves, by what it found."""
    where, name = place(source), f'"{clip(label)}"'
    if baseline:
        return f"Started watching {where} for {name}"
    if not queued:
        return f"Checked {where} for {name}: nothing new"
    return f"Found {queued} new for {name}"


def summary(
    user_id: Any,
    *,
    pending: list[str],
    watching: list[dict[str, Any]],
    busy: bool = False,
    switched_off: Optional[str] = None,
) -> dict[str, Any]:
    """The buddy's whole answer. *pending* is one short verb phrase per
    waiting card ("send an email"); *watching* the live watches
    ({"text", "every", "next_at"}, and for a trigger its id and "checked 40 s
    ago"); *busy* other work the runtime counts (services.agent.cancel.busy);
    *switched_off* why the owner's watches are not running, when they are
    not. With nothing watched, ``action`` is the "Watch my email" offer."""
    log = _users.get(str(user_id)) or _Log()
    now = _now()
    if log.work:
        current = log.work[-1]
        state, headline = "working", current.step or current.doing
    elif busy:
        state, headline = "working", "Working on it…"
    elif pending:
        state = "waiting_for_you"
        headline = (
            f"Waiting for your OK to {pending[0]}"
            if len(pending) == 1
            else f"Waiting for your OK on {len(pending)} things"
        )
    elif log.stopped_at is not None and now - log.stopped_at < STOP_SHOWS_FOR:
        state, headline = "paused", STOPPED_HEADLINE
    elif watching:
        state = "watching"
        shown = ", ".join(
            f"{w['text']} · {w['checked']}" if w.get("checked") else f"{w['text']} {w['every']}".strip()
            for w in watching[:2]
        )
        more = f" and {len(watching) - 2} more" if len(watching) > 2 else ""
        headline = f"Watching: {shown}{more}"
    elif switched_off:
        state, headline = "paused", switched_off
    else:
        state, headline = "idle", IDLE_HEADLINE
    recent = [{"at": at.isoformat(), "text": text} for at, text in reversed(log.recent)]
    return {
        "state": state,
        "headline": headline,
        "pending_approvals": len(pending),
        "watching": watching,
        "recent": recent[:RECENT_SHOWN],
        "action": None if watching else dict(WATCH_EMAIL_ACTION),
    }


def reset() -> None:
    """Forget everything (tests)."""
    _users.clear()
