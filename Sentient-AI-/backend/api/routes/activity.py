"""Serves GET /activity/now: what Crawler is doing for the signed-in user right
now, in one state and one sentence, with what it is watching and its last few
steps.

Why it exists: the desktop app's on-screen buddy and the main window's status
chip poll this every few seconds, so the owner can always see that Crawler is
alive and what it is up to (services/activity.py holds the live part). The
watching list is read here from the owner's active triggers and scheduled
tasks, minus those whose switch is off, each polled trigger with when it was
last checked and last fired (and its id, for "Check now"); with nothing
watched the answer carries the "Watch my email" action; the waiting cards come from the
runtime's approval store and are named by a short verb phrase only
("send an email"), never by their arguments.

Owner-scoped like every other resource: the user comes from the JWT.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from models.user import User
from services import activity
from services.action_text import short_phrase
from services.agent import cancel as agent_cancel
from services.auth import get_current_user

router = APIRouter(prefix="/activity", tags=["activity"])

_TRIGGERS_OFF = 'Your triggers are switched off. Turn on "Tell me when something happens in my apps" in Settings.'
_SCHEDULES_OFF = 'Your scheduled tasks are switched off. Turn on "Scheduled tasks and daily briefing" in Settings.'


class WatchOut(BaseModel):
    text: str
    every: str
    next_at: Optional[str]
    # A polled trigger's: "Check now" takes its id.
    trigger_id: Optional[str] = None
    checked: Optional[str] = None
    last_fired: Optional[str] = None


class ActionOut(BaseModel):
    label: str
    href: str


class RecentOut(BaseModel):
    at: str
    text: str


class ActivityNow(BaseModel):
    # "off" is the buddy's own word for "Crawler is not answering"; this
    # route never says it.
    state: Literal["working", "waiting_for_you", "watching", "idle", "paused", "off"]
    headline: str
    pending_approvals: int
    watching: list[WatchOut]
    recent: list[RecentOut]
    action: Optional[ActionOut] = None


def every(minutes: Any) -> str:
    """ "every 5 min", "every hour", "every 2 hours", "every day"."""
    m = max(1, int(minutes or 1))
    if m % 1440 == 0:
        return "every day" if m == 1440 else f"every {m // 1440} days"
    if m % 60 == 0:
        return "every hour" if m == 60 else f"every {m // 60} hours"
    return f"every {m} min"


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


async def _watching(
    db: AsyncSession, user_id: Any, enabled: frozenset[str]
) -> tuple[list[dict[str, Any]], Optional[str]]:
    """The owner's live watches, soonest first, and why the rest are not
    running when a switch is off."""
    from models.connector import ConnectorConfig, connector_type_key
    from models.event_trigger import EventTrigger
    from models.scheduled_task import ScheduledTask
    from services.imessage.autopilot import CAPABILITY as AUTOPILOT
    from services.imessage.autopilot import IMESSAGE
    from services.triggers.sources import source_app

    triggers = (
        await db.execute(
            select(
                EventTrigger.id,
                EventTrigger.last_checked_at,
                EventTrigger.last_fired_at,
                EventTrigger.label,
                EventTrigger.source,
                EventTrigger.interval_minutes,
                EventTrigger.next_check_at,
                EventTrigger.filters,
                ConnectorConfig.connector_type,
            )
            .outerjoin(ConnectorConfig, ConnectorConfig.id == EventTrigger.connector_id)
            .where(EventTrigger.user_id == user_id, EventTrigger.status == "active")
        )
    ).all()
    tasks = (
        await db.execute(
            select(ScheduledTask.label, ScheduledTask.kind, ScheduledTask.next_run_at).where(
                ScheduledTask.user_id == user_id, ScheduledTask.status == "active"
            )
        )
    ).all()

    items: list[dict[str, Any]] = []
    off: Optional[str] = None
    for t in triggers:
        if "event_triggers" not in enabled or (t.source == IMESSAGE and AUTOPILOT not in enabled):
            off = off or _TRIGGERS_OFF
            continue
        name = f'"{activity.clip(t.label)}"'
        if t.source == IMESSAGE:
            people = len((t.filters or {}).get("senders") or ())
            who = "1 person" if people == 1 else f"{people} people"
            items.append({"text": f"Messages from {who}", "every": "every few seconds", "next_at": None})
        elif t.source == "page.changed":
            items.append({"text": f"Page watch {name}", "every": "", "next_at": None})
        else:
            kind = connector_type_key(t.connector_type) if t.connector_type is not None else None
            items.append(
                {
                    "text": f"{source_app(t.source, kind)} {name}",
                    "every": every(t.interval_minutes),
                    "next_at": _iso(t.next_check_at),
                    "trigger_id": str(t.id),
                    "checked": f"checked {activity.ago(t.last_checked_at)}" if t.last_checked_at else "not checked yet",
                    "last_fired": f"last fired {activity.ago(t.last_fired_at)}" if t.last_fired_at else None,
                }
            )
    for task in tasks:
        # A feature's nudge has its own switch; prompts and the briefing
        # need the scheduled tasks one.
        if task.kind != "nudge" and "scheduled_tasks" not in enabled:
            off = off or _SCHEDULES_OFF
            continue
        items.append({"text": f'Scheduled "{activity.clip(task.label)}"', "every": "", "next_at": _iso(task.next_run_at)})
    items.sort(key=lambda w: w["next_at"] or "")
    return items, off


@router.get("/now", response_model=ActivityNow)
async def activity_now(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """What Crawler is doing for the caller right now."""
    uid = str(current_user.id)
    runtime = getattr(request.app.state, "agent_runtime", None)
    cards = await runtime.list_pending_approvals(uid) if runtime is not None else []
    installation = getattr(request.app.state, "installation", None)
    enabled: frozenset[str] = await installation.enabled_keys() if installation is not None else frozenset()
    watching, off = await _watching(db, current_user.id, enabled)
    return activity.summary(
        uid,
        pending=[short_phrase(card.tool_name) for card in cards],
        watching=watching,
        busy=agent_cancel.busy(uid),
        switched_off=off,
    )
