"""New texts read off the Messages window, for a Mac where chat.db cannot be
opened.

Why it exists: the heartbeat reads texts from chat.db, which needs Full Disk
Access, and on the owner's Mac (macOS 27.3, 2026-12-18) no such switch could
be found: the Privacy page it used to be on grants only "Control your entire
Mac", which Crawler already has. That permission (Accessibility, the one
"Control this computer" uses) reads the Messages window in the background.
The owner's words: "can you not let crawler just use mouse and keyboard and
navigate the computer itself".

What is read, and nothing more: the conversation list (name, newest line,
time) and the lines of the one chat that is open in the window. Nothing is
clicked, typed, scrolled or brought forward, so no chat is marked read.

A text counts as new and theirs only when code can tell that it is:
- in the open chat, a line that was not there at the last look and whose
  sender is that chat's own name (a chat with any other sender is a group
  chat and is left alone, like chat.db's one-on-one rule);
- in any other chat, a changed newest line on a row the window marks unread
  (an unread row's newest line cannot be the owner's own).
Everything else is skipped: a row's newest line alone does not say who wrote
it.

``knows_them`` is decided here, never by the text: the chat is the open one,
its name is a saved contact's (not a number, an address or a guessed "Maybe:"
name; a stranger cannot put themselves in the owner's contacts) and at least
*known_owner* of its lines on screen are the owner's own.

ponytail: only the open chat is read in full; texts in other chats are seen
by their newest line, and only when the row says unread. Read chat.db when
Full Disk Access can be granted: it has every text.

Connects to: services/automation/heartbeat.py (the fallback when chat.db is
unreadable), services/tools/computer/backend.py (``Node``, ``outline``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

APP = "Messages"
MAX_NODES = 3000
MAX_TEXT = 2000

_SEP = ", "
# The last part of a row's or a line's label: when it was sent.
_WHEN = re.compile(
    r"(?:\d{1,2}:\d{2}\s?[AP]M|today|yesterday|(?:mon|tues|wednes|thurs|fri|satur|sun)day"
    r"|\d{1,2}/\d{1,2}/\d{2,4}|[A-Za-z]{3,9}\.? \d{1,2}(?:, \d{4})?)",
    re.IGNORECASE,
)
_UNREAD = re.compile(r"(?:\d+ )?unread(?: messages?)?", re.IGNORECASE)
# The owner's own lines: "Your iMessage", "Your text message".
_OWN = re.compile(r"your\b", re.IGNORECASE)
_MENTIONS = re.compile(r"\d+ mentions?", re.IGNORECASE)
_NOT_TEXT = frozenset({"reply…", "reply...", "reply preview", "edited"})
_NOT_A_NAME = re.compile(r"[+\d\s().\-]+")


@dataclass(frozen=True)
class Line:
    me: bool
    sender: str
    text: str
    when: str


@dataclass(frozen=True)
class Row:
    name: str
    preview: str
    when: str
    unread: bool


@dataclass(frozen=True)
class Window:
    open_chat: str
    rows: tuple[Row, ...]
    lines: tuple[Line, ...]


def _role(node: Any) -> str:
    return str(getattr(node, "role", "") or "").strip().lower()


def _name(node: Any) -> str:
    return str(getattr(node, "name", "") or "").strip()


def _walk(node: Any) -> Iterable[Any]:
    yield node
    for child in getattr(node, "children", ()) or ():
        yield from _walk(child)


def _group(nodes: Sequence[Any], name: str) -> Optional[Any]:
    for root in nodes:
        for node in _walk(root):
            if _role(node) == "group" and _name(node) == name:
                return node
    return None


def _row(label: str) -> Optional[Row]:
    parts = [p.strip() for p in label.split(_SEP) if p.strip()]
    unread = any(_UNREAD.fullmatch(p) for p in parts)
    parts = [p for p in parts if not _UNREAD.fullmatch(p) and p.lower() != "pinned"]
    if not parts:
        return None
    name, rest = parts[0], parts[1:]
    when = rest.pop() if rest and _WHEN.fullmatch(rest[-1]) else ""
    return Row(name, _SEP.join(rest)[:MAX_TEXT], when, unread)


def _line(node: Any) -> Optional[Line]:
    parts = [p.strip() for p in _name(node).split(_SEP)]
    if len(parts) < 2 or not parts[0]:
        return None
    sender, rest = parts[0], parts[1:]
    when = rest.pop() if rest and _WHEN.fullmatch(rest[-1]) else ""
    # The bubble's own text when the window gives it; a text with a link or
    # an address has none, and its words are the label's middle.
    text = next(
        (
            str(n.value).strip()
            for n in _walk(node)
            if _role(n) == "text area" and getattr(n, "value", None)
        ),
        "",
    )
    if not text:
        words: list[str] = []
        for part in rest:
            if _MENTIONS.fullmatch(part):
                break
            if part.lower() not in _NOT_TEXT:
                words.append(part)
        text = _SEP.join(words).strip()
    if not text:
        return None
    return Line(bool(_OWN.match(sender)), sender, text[:MAX_TEXT], when)


def read(nodes: Sequence[Any]) -> Optional[Window]:
    """The Messages window in *nodes* (``backend.outline``), or None when it
    is not the window with the conversation list."""
    listing = _group(nodes, "Conversations")
    if listing is None or not nodes:
        return None
    rows = tuple(
        row
        for row in (_row(_name(n)) for n in getattr(listing, "children", ()) or ())
        if row is not None
    )
    talk = _group(nodes, "Messages")
    lines = tuple(
        line
        for line in (
            _line(n) for n in (getattr(talk, "children", ()) or ()) if _role(n) == "group"
        )
        if line is not None
    )
    return Window(_name(nodes[0]), rows, lines)


def saved_contact(name: str) -> bool:
    """Whether a chat's name is one from the owner's contacts: not a number,
    not an address, not a name Messages only guessed."""
    name = name.strip()
    return bool(
        name
        and "@" not in name
        and not _NOT_A_NAME.fullmatch(name)
        and not name.lower().startswith("maybe")
    )


class Watcher:
    """Remembers what the window showed at the last look and says which
    texts are new and theirs (the first look only notes where it starts)."""

    def __init__(self, *, known_owner: int, recent: int, recent_chars: int) -> None:
        self._known_owner = known_owner
        self._recent = recent
        self._recent_chars = recent_chars
        self._open: Optional[str] = None
        self._lines: tuple[Line, ...] = ()
        self._rows: Optional[dict[str, tuple[str, str]]] = None

    def _fresh(self, window: Window) -> tuple[Line, ...]:
        """The open chat's lines that were not there at the last look. None
        when the chat changed, or when the last look's final lines are no
        longer on screen (scrolled away): there is no telling what is new."""
        before, now = self._lines, window.lines
        if window.open_chat != self._open or not before:
            return ()
        tail = before[-2:]
        for end in range(len(now), len(tail) - 1, -1):
            if now[end - len(tail) : end] == tail:
                return now[end:]
        return ()

    def new_texts(self, window: Window) -> list[dict[str, Any]]:
        first = self._rows is None
        fresh = () if first else self._fresh(window)
        seen = self._rows or {}
        out: list[dict[str, Any]] = []

        one_on_one = all(line.me or line.sender == window.open_chat for line in window.lines)
        if one_on_one:
            mine = sum(1 for line in window.lines if line.me)
            known = saved_contact(window.open_chat) and mine >= self._known_owner
            for at, line in enumerate(fresh, len(window.lines) - len(fresh)):
                if line.me:
                    continue
                out.append(
                    {
                        "from": window.open_chat,
                        "at": line.when,
                        "text": line.text,
                        "texted_before": {
                            "texts": len(window.lines),
                            "from_owner": mine,
                            "knows_them": known,
                        },
                        "recent": [
                            {"me": prior.me, "text": prior.text[: self._recent_chars]}
                            for prior in window.lines[max(0, at - self._recent) : at]
                        ],
                    }
                )
        if not first:
            for row in window.rows:
                if row.name == window.open_chat or not row.unread or not row.preview:
                    continue
                if seen.get(row.name) != (row.preview, row.when):
                    out.append(
                        {
                            "from": row.name,
                            "at": row.when,
                            "text": row.preview,
                            "only_newest_line_seen": True,
                            "texted_before": {"knows_them": False},
                        }
                    )
        self._open, self._lines = window.open_chat, window.lines
        self._rows = {row.name: (row.preview, row.when) for row in window.rows}
        return out
