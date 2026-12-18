"""Read-only access to Messages' ``chat.db``: new incoming one-to-one texts,
the recent messages of one chat, and the ``attributedBody`` decoder.

Why it exists: the text autopilot (services.imessage.poller) needs the texts
people send the owner. The database is only ever opened read-only
(``file:...?mode=ro``), never written. macOS needs Full Disk Access for the
process to open it; without it ``sqlite3`` fails to open and ``Unavailable``
is raised, which the poller turns into the capability's "needs setup" state.

Group chats are never read as triggers: a message counts only when its chat
has exactly one other participant and is a one-to-one chat (style 45, no room
name). Reactions and other non-text items (``associated_message_type`` /
``item_type`` not 0) are skipped.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote

DEFAULT_PATH = os.path.expanduser("~/Library/Messages/chat.db")
# Messages' epoch: 2001-01-01 UTC; ``message.date`` counts nanoseconds from it
# (seconds on very old macOS).
_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)
_ONE_TO_ONE_STYLE = 45
MAX_TEXT_CHARS = 2000
# Most messages one poll reads (a long outage must not flood the queue).
MAX_NEW = 50


class Unavailable(Exception):
    """chat.db could not be opened or read (no Full Disk Access, no Messages)."""


@dataclass(frozen=True)
class Incoming:
    rowid: int
    sender: str  # normalized handle
    chat_id: int
    text: str
    at: datetime


@dataclass(frozen=True)
class ChatLine:
    rowid: int
    from_me: bool
    text: str
    at: datetime


# -- attributedBody ---------------------------------------------------------


def decode_attributed_body(blob: Optional[bytes]) -> str:
    """The plain text of an ``attributedBody`` typedstream: the NSString
    payload after the ``NSString`` class marker and its ``+`` type byte,
    whose length is one byte, or 0x81 and 2 bytes little-endian, or 0x82
    and 4 bytes. "" for anything that does not parse."""
    if not blob:
        return ""
    data = bytes(blob)
    marker = data.find(b"NSString")
    if marker < 0:
        return ""
    plus = data.find(b"+", marker + 8, marker + 8 + 16)
    if plus < 0:
        return ""
    i = plus + 1
    if i >= len(data):
        return ""
    head = data[i]
    if head == 0x81:
        size, i = int.from_bytes(data[i + 1 : i + 3], "little"), i + 3
    elif head == 0x82:
        size, i = int.from_bytes(data[i + 1 : i + 5], "little"), i + 5
    else:
        size, i = head, i + 1
    if size <= 0 or i + size > len(data):
        return ""
    return data[i : i + size].decode("utf-8", errors="replace")


# -- handles ----------------------------------------------------------------

_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[a-z]{2,24}$")


def normalize_handle(value: object) -> Optional[str]:
    """A handle as one comparable string: an email lower-cased, a phone as
    ``+`` and digits (a 10-digit number reads as US, +1). None when it is
    neither."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if "@" in text:
        return text if _EMAIL_RE.match(text) else None
    if not re.fullmatch(r"[+\d\s().\-]{7,24}", text):
        return None
    digits = re.sub(r"\D", "", text)
    if not text.startswith("+"):
        if len(digits) == 10:
            digits = "1" + digits
        elif not (len(digits) == 11 and digits.startswith("1")):
            return None
    return f"+{digits}" if 8 <= len(digits) <= 15 else None


# -- reading ------------------------------------------------------------------


def _connect(path: str) -> sqlite3.Connection:
    try:
        conn = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True, timeout=2.0)
        conn.execute("SELECT 1 FROM message LIMIT 1")
        return conn
    except sqlite3.Error as exc:
        raise Unavailable(type(exc).__name__) from None


def _when(value: Any) -> datetime:
    raw = int(value or 0)
    seconds = raw / 1e9 if raw > 10**11 else raw
    return _EPOCH + timedelta(seconds=seconds)


def _text(text: object, body: object) -> str:
    value = text if isinstance(text, str) and text.strip() else decode_attributed_body(body)  # type: ignore[arg-type]
    return value.replace("￼", "").strip()[:MAX_TEXT_CHARS]


def max_rowid(path: str = DEFAULT_PATH) -> int:
    conn = _connect(path)
    try:
        return int(conn.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0])
    except sqlite3.Error as exc:
        raise Unavailable(type(exc).__name__) from None
    finally:
        conn.close()


_NEW_SQL = """
SELECT m.ROWID, h.id, cmj.chat_id, m.text, m.attributedBody, m.date
FROM message m
JOIN handle h ON h.ROWID = m.handle_id
JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
JOIN chat c ON c.ROWID = cmj.chat_id
WHERE m.ROWID > ? AND m.ROWID <= ?
  AND m.is_from_me = 0
  AND COALESCE(m.associated_message_type, 0) = 0
  AND COALESCE(m.item_type, 0) = 0
  AND c.style = ?
  AND COALESCE(c.room_name, '') = ''
  AND (SELECT COUNT(*) FROM chat_handle_join chj WHERE chj.chat_id = c.ROWID) = 1
ORDER BY m.ROWID
LIMIT ?
"""


def new_incoming(after: int, upto: int, path: str = DEFAULT_PATH) -> list[Incoming]:
    """Incoming one-to-one texts with ROWID in (after, upto], oldest first."""
    conn = _connect(path)
    try:
        rows = conn.execute(_NEW_SQL, (after, upto, _ONE_TO_ONE_STYLE, MAX_NEW)).fetchall()
    except sqlite3.Error as exc:
        raise Unavailable(type(exc).__name__) from None
    finally:
        conn.close()
    found = []
    for rowid, handle, chat_id, text, body, date in rows:
        sender = normalize_handle(handle)
        words = _text(text, body)
        if sender and words:
            found.append(Incoming(int(rowid), sender, int(chat_id), words, _when(date)))
    return found


def history(chat_id: int, upto: int, path: str = DEFAULT_PATH) -> tuple[int, int]:
    """(texts in one chat up to ROWID *upto*, how many of them the owner
    sent): how well the owner knows the person, as two counts and no words."""
    conn = _connect(path)
    try:
        row = conn.execute(
            """SELECT COUNT(*), COALESCE(SUM(m.is_from_me), 0)
               FROM message m JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
               WHERE cmj.chat_id = ? AND m.ROWID <= ?
                 AND COALESCE(m.associated_message_type, 0) = 0""",
            (chat_id, upto),
        ).fetchone()
    except sqlite3.Error as exc:
        raise Unavailable(type(exc).__name__) from None
    finally:
        conn.close()
    return int(row[0] or 0), int(row[1] or 0)


def recent_lines(
    chat_id: int, upto: int, limit: int = 10, path: str = DEFAULT_PATH
) -> list[ChatLine]:
    """The last *limit* text messages of one chat up to ROWID *upto*, both
    directions, oldest first."""
    conn = _connect(path)
    try:
        rows = conn.execute(
            """SELECT m.ROWID, m.is_from_me, m.text, m.attributedBody, m.date
               FROM message m JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
               WHERE cmj.chat_id = ? AND m.ROWID <= ?
                 AND COALESCE(m.associated_message_type, 0) = 0
               ORDER BY m.ROWID DESC LIMIT ?""",
            (chat_id, upto, limit),
        ).fetchall()
    except sqlite3.Error as exc:
        raise Unavailable(type(exc).__name__) from None
    finally:
        conn.close()
    lines = [ChatLine(int(r[0]), bool(r[1]), _text(r[2], r[3]), _when(r[4])) for r in rows]
    return [line for line in reversed(lines) if line.text]
