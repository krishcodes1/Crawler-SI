"""Reads new iMessages for the active ``imessage.received`` triggers every few
seconds and queues one trigger event per text from an allowlisted sender.

Why it exists: Messages has no API, so new texts are read from its chat.db,
read-only (services.imessage.chatdb). Like the page-watch sweeper it re-reads
its switches before every pass (``enabled``: "Text autopilot" and "Event
triggers"), backs off after failures, and never replays history: a trigger
with no cursor (new, or resumed) starts at the current newest message. Each
trigger keeps the last ROWID it handled in ``event_triggers.cursor``. A queued
event holds the sender, the chat and the ROWID, never the text (the run reads
the chat when it starts). Group chats never queue anything. When chat.db
cannot be opened (no Full Disk Access) the state the capability's probe shows
becomes "denied" and the poller waits before trying again.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import structlog
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from services import activity
from services.imessage import chatdb
from services.imessage.autopilot import EVERYONE_KEY, IMESSAGE
from services.notifications.sweeper import Gate, SweepLoop, backoff_minutes

logger = structlog.get_logger(__name__)

POLL_SECONDS = 3.0
# What the text_autopilot probe reports ("unknown", "granted", "denied").
ACCESS: dict[str, str] = {"state": "unknown", "detail": ""}


class IMessagePoller:
    """``triggers`` is the TriggerService (its ``act_now`` runs the queued
    events at once instead of at the next minute's sweep)."""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        *,
        triggers: Any = None,
        enabled: Optional[Gate] = None,
        path: str = chatdb.DEFAULT_PATH,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        interval_seconds: float = POLL_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._triggers = triggers
        self._path = path
        self._clock = clock
        self._errors = 0
        self._retry_at: Optional[datetime] = None
        self.loop = SweepLoop(
            name="imessage", interval_seconds=interval_seconds, sweep=self.sweep, enabled=enabled
        )

    async def start(self) -> None:
        await self.loop.start()

    async def stop(self) -> None:
        await self.loop.stop()

    async def run_once(self) -> int:
        return await self.loop.run_once()

    async def sweep(self) -> int:
        """One pass; returns how many events were queued."""
        from models.event_trigger import EventTrigger

        now = self._clock()
        if self._retry_at is not None and now < self._retry_at:
            return 0
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        EventTrigger.id,
                        EventTrigger.user_id,
                        EventTrigger.filters,
                        EventTrigger.cursor,
                    ).where(EventTrigger.source == IMESSAGE, EventTrigger.status == "active")
                )
            ).all()
        if not rows:
            return 0  # nothing listens: chat.db is not opened at all
        try:
            top = await asyncio.to_thread(chatdb.max_rowid, self._path)
            cursors = {row.id: _cursor(row.cursor) for row in rows}
            known = [c for c in cursors.values() if c is not None and c < top]
            texts = (
                await asyncio.to_thread(chatdb.new_incoming, min(known), top, self._path)
                if known
                else []
            )
        except chatdb.Unavailable:
            self._errors += 1
            self._retry_at = now + timedelta(minutes=backoff_minutes(1, self._errors - 1, 30))
            if ACCESS["state"] != "denied":
                logger.warning("imessage_chat_db_unavailable")
            ACCESS.update(
                state="denied",
                detail="Crawler can't open Messages' history: it needs Full Disk Access.",
            )
            return 0
        self._errors, self._retry_at = 0, None
        ACCESS.update(state="granted", detail="")
        queued = 0
        # A sender a person-by-person trigger lists is that trigger's, never
        # also "Ask me about every text"'s: one run per text.
        listed: dict[Any, set[str]] = {}
        for row in rows:
            listed.setdefault(row.user_id, set()).update((row.filters or {}).get("senders") or ())
        for row in rows:
            cursor = cursors[row.id]
            everyone = (row.filters or {}).get(EVERYONE_KEY) is True
            allow = set((row.filters or {}).get("senders") or ())
            if cursor is not None and cursor <= top:
                for text in texts:
                    takes = text.sender not in listed[row.user_id] if everyone else text.sender in allow
                    if text.rowid > cursor and takes:
                        queued += await self._queue(row, text, now)
            if cursor != top:
                await self._save_cursor(row.id, top, now, baseline=cursor is None)
        if self._triggers is not None:
            await self._triggers.act_now([row.id for row in rows])
        return queued

    async def _queue(self, row: Any, text: chatdb.Incoming, now: datetime) -> int:
        from models.event_trigger import TriggerEvent
        from services.triggers import facts as shape

        async with self._session_factory() as session:
            session.add(
                TriggerEvent(
                    id=uuid.uuid4(),
                    trigger_id=row.id,
                    user_id=row.user_id,
                    external_key=shape.external_key(IMESSAGE, str(text.rowid)),
                    status="pending",
                    facts={
                        "kind": "imessage",
                        "sender": text.sender,
                        "chat_id": text.chat_id,
                        "rowid": text.rowid,
                        "at": shape.iso(text.at),
                    },
                    detected_at=now,
                )
            )
            try:
                await session.commit()
                activity.note(row.user_id, "Got a new text from someone you're watching")
                return 1
            except IntegrityError:
                await session.rollback()
                return 0

    async def _save_cursor(
        self, trigger_id: Any, top: int, now: datetime, *, baseline: bool
    ) -> None:
        from models.event_trigger import EventTrigger

        values: dict[str, Any] = {"cursor": {"rowid": top}, "last_checked_at": now}
        if baseline:
            values["baseline_at"] = now
        async with self._session_factory() as session:
            await session.execute(
                update(EventTrigger)
                .where(EventTrigger.id == trigger_id)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            await session.commit()


def _cursor(value: Any) -> Optional[int]:
    rowid = value.get("rowid") if isinstance(value, dict) else None
    return rowid if isinstance(rowid, int) and not isinstance(rowid, bool) and rowid >= 0 else None
