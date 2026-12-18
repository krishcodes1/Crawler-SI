"""``imessage.reply``: text back the one person whose text started a text
autopilot run, in the same one-to-one chat.

Why it exists: the autopilot confirms a booking ("Booked: ..., confirmation
...") or asks a missing detail where the friend asked. It is the narrowest
send there is: the recipient is never the model's to choose (it is the sender
the run was started for, ``autopilot.TARGET``, bound into the card as
``_reply`` and checked again in code when it runs), the text is capped and
carries no link or email address, and Messages is driven by one fixed
AppleScript run with ``osascript`` through ``create_subprocess_exec`` (no
shell): recipient and text are passed as ``argv`` (``on run argv``), never put
into the script. Outside an autopilot run nothing can propose it (the precheck
refuses), and an approved card still checks the trigger is active and the
recipient is on its allowlist.

``imessage.send``: a text the owner asked for ("text Eddy that ..."), behind
one card that shows who and what. Driving the Messages window instead took
five cards (compose, To, the name, the message, Enter) and once typed the
message into "To:" (2026-12-18). The recipient on the card is never the
model's word: a name is looked up in what Messages itself lists (a second
fixed script, read-only), the card stores that number under ``_send``, and
the approved call texts that number and nothing else. A name that matches
nobody, or more than one person, gets no card: the model is told to ask the
owner. Never inside a text autopilot run, never without its card.
"""

from __future__ import annotations

import asyncio
import re
import sys
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence

import structlog

from services.agent import cancel as agent_cancel
from services.imessage import autopilot
from services.imessage.chatdb import normalize_handle

logger = structlog.get_logger(__name__)

IMESSAGE_RULE_POLICY = "imessage_rule"
REPLY_KEY = "_reply"
OSASCRIPT = "/usr/bin/osascript"
# Fixed: nothing from the model, the page or the text ever becomes script.
SCRIPT = """on run argv
  set theRecipient to item 1 of argv
  set theText to item 2 of argv
  tell application "Messages"
    set theService to 1st account whose service type = iMessage
    set theBuddy to participant theRecipient of theService
    send theText to theBuddy
  end tell
end run"""
SEND_TIMEOUT_S = 20.0
SEND_KEY = "_send"
MAX_SEND_CHARS = 1000
MAX_TO_CHARS = 80
MAX_MATCHES = 5
LOOKUP_TIMEOUT_S = 8.0
# Read-only and fixed: the names and handles of everyone in the owner's
# conversations, as Messages itself lists them, so a name becomes the number
# the card shows. Takes no argument at all. A chat lists its participants; an
# account does not (asking it for every participant is an error at run time,
# which is what this script did until 2026-12-18). A chat that will not
# answer is skipped, and a name and its handle are added together or not at
# all, so the two lists stay in step. When no chat answers at all the script
# fails with the last error's number, so "nobody by that name" is never said
# for a lookup that did not work.
# ponytail: two questions a chat; one bulk question if a long chat list is slow.
PEOPLE_SCRIPT = """on run
  set theNames to {}
  set theHandles to {}
  set lastError to 0
  tell application "Messages"
    repeat with theChat in (get chats)
      try
        set chatNames to name of participants of theChat
        set chatHandles to handle of participants of theChat
        repeat with i from 1 to count of chatHandles
          set aName to (item i of chatNames) as text
          set aHandle to (item i of chatHandles) as text
          set end of theNames to aName
          set end of theHandles to aHandle
        end repeat
      on error number errorNumber
        set lastError to errorNumber
      end try
    end repeat
  end tell
  if lastError is not 0 and (count of theNames) = 0 then error "no chat listed its people" number lastError
  set AppleScript's text item delimiters to linefeed
  return ((count of theNames) as text) & linefeed & (theNames as text) & linefeed & (theHandles as text)
end run"""
_CONTROL_HINT = (
    "Either macOS is waiting for the owner's OK to let Crawler control Messages (the question "
    "may be on the Mac's screen; or System Settings, Privacy & Security, Automation, Crawler AI, "
    "Messages), or Messages gave an error."
)
# The number AppleScript ends an error with, e.g. "... (-1743)": all that is
# logged of it, since the sentence before it can name a person.
_SCRIPT_ERROR_RE = re.compile(rb"\((-?\d+)\)\s*$")
_KEYS = frozenset({"text", "to"})
_LINK_RE = re.compile(
    r"https?://|www\.|\b[a-z0-9-]+\.(?:com|net|org|io|co|app|me|ly|gg|xyz|link)\b", re.I
)
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", re.I)
_HIDDEN_RE = re.compile("[\u0000-\u0008\u000b-\u001f\u007f​-‏‪-‮⁠-⁤﻿]")


def _refused(error: str, rule: str = "invalid_arguments") -> dict[str, Any]:
    return {"ok": False, "refused": True, "rule": rule, "error": error, "reason": error}


def clean_text(value: Any) -> tuple[Optional[str], Optional[str]]:
    """The text to send, or why it may not be sent."""
    if not isinstance(value, str):
        return None, "imessage.reply needs 'text'."
    text = _HIDDEN_RE.sub("", value).strip()
    if not text:
        return None, "imessage.reply needs 'text'."
    if len(text) > autopilot.MAX_REPLY_CHARS:
        return None, f"Keep the text under {autopilot.MAX_REPLY_CHARS} characters."
    if _LINK_RE.search(text) or _EMAIL_RE.search(text):
        return None, "A text back may not carry a link or an email address."
    return text, None


def clean_send_text(value: Any) -> tuple[Optional[str], Optional[str]]:
    """The text of an owner-asked ``imessage.send``, or why not. It may carry
    a link (the card shows every character); nothing unseen is sent."""
    if not isinstance(value, str) or not _HIDDEN_RE.sub("", value).strip():
        return None, "imessage.send needs 'text'."
    text = _HIDDEN_RE.sub("", value).strip()
    if len(text) > MAX_SEND_CHARS:
        return None, f"Keep the text under {MAX_SEND_CHARS} characters."
    return text, None


def pretty(handle: str) -> str:
    """+17325550156 as +1 (732) 555-0156; anything else as it is."""
    us = re.fullmatch(r"\+1(\d{3})(\d{3})(\d{4})", handle)
    return f"+1 ({us[1]}) {us[2]}-{us[3]}" if us else handle


def match_people(query: str, listed: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """Who *query* names among Messages' (name, handle) pairs, one pair a
    person. The whole name wins; else every word of the query has to start
    a word of the name. Someone listed with no name never matches."""
    words = query.casefold().split()
    best: dict[str, tuple[str, str]] = {}
    exact: list[str] = []
    for raw_name, raw_handle in listed:
        handle, name = normalize_handle(raw_handle), " ".join(str(raw_name).split())
        if handle is None or not name or normalize_handle(name) is not None:
            continue
        have = name.casefold().split()
        if not words or not all(any(h.startswith(w) for h in have) for w in words):
            continue
        key = name.casefold()
        if have == words:
            exact.append(key)
        kept = best.get(key)
        # ponytail: one handle a name, a phone before an email; two people
        # with the very same name read as one (ask by number then).
        if kept is None or ("@" in kept[1] and "@" not in handle):
            best[key] = (name, handle)
    return [pair for key, pair in best.items() if not exact or key in exact]


class IMessageToolkit:
    """``imessage.reply`` and ``imessage.send`` for the executor.
    ``session_factory`` reads the trigger an approved reply card was made for."""

    def __init__(self, session_factory: Optional[Callable[[], Any]] = None) -> None:
        self._session_factory = session_factory
        # (user, the "to" the model gave) -> who Messages says that is, from
        # the precheck to the bind that follows it.
        self._resolved: dict[tuple[str, str], dict[str, str]] = {}

    # -- imessage.send: a text the owner asked for, behind one card -------------

    async def precheck_send(
        self, params: Mapping[str, Any], user_id: str
    ) -> Optional[dict[str, Any]]:
        """Why this text gets no card, or None once the recipient is known."""
        if SEND_KEY in params:
            return _refused("The recipient is Crawler's to fill in, never given.", "recipient")
        extra = sorted(set(params) - _KEYS)
        if extra:
            return _refused(f"Unknown argument(s) for imessage.send: {', '.join(extra)}.")
        if autopilot.TARGET.get() is not None:
            return _refused(
                "In a text autopilot run the only text is imessage.reply, back to the person "
                "who texted.",
                "autopilot_run",
            )
        _text, err = clean_send_text(params.get("text"))
        if err:
            return _refused(err)
        given = params.get("to")
        if not isinstance(given, str) or not given.strip() or len(given) > MAX_TO_CHARS:
            return _refused(
                "imessage.send needs 'to': a name as Messages shows it, a phone number or an "
                "email address."
            )
        if sys.platform != "darwin":
            return _refused("Texting works only when Crawler runs on a Mac.", "not_mac")
        listed = await people()
        handle, name = normalize_handle(given), ""
        if handle is not None:
            name = next(
                (
                    " ".join(n.split())
                    for n, h in listed or ()
                    if normalize_handle(h) == handle and normalize_handle(n) is None
                ),
                "",
            )
        elif listed is None:
            return _refused(
                f"I couldn't look up names in Messages. {_CONTROL_HINT} Or give the number.",
                "lookup_failed",
            )
        else:
            hits = match_people(given, listed)
            if not hits:
                return _refused(
                    f"Nobody in Messages is called {given.strip()!r}. Ask the owner for the "
                    "number, or the name as Messages shows it.",
                    "unknown_recipient",
                )
            if len(hits) > 1:
                names = ", ".join(
                    f"{n} ({h if '@' in h else 'ends ' + h[-4:]})" for n, h in hits[:MAX_MATCHES]
                )
                return _refused(
                    f"More than one person matches: {names}. Ask the owner which one, then "
                    "give that full name or number.",
                    "ambiguous_recipient",
                )
            name, handle = hits[0]
        if len(self._resolved) > 64:
            self._resolved.clear()
        self._resolved[(str(user_id), given)] = {"to": handle, "name": name}
        return None

    def bind_send(self, params: Mapping[str, Any], user_id: str) -> dict[str, Any]:
        """The card's arguments: who Messages says it is, the text as sent."""
        given = params.get("to")
        bound = self._resolved.pop((str(user_id), given), None) if isinstance(given, str) else None
        text, _err = clean_send_text(params.get("text"))
        if bound is None or text is None:
            return dict(params)  # no recipient of Crawler's: the approved call refuses
        return {"to": bound["name"] or pretty(bound["to"]), "text": text, SEND_KEY: bound}

    def describe_send(self, params: Mapping[str, Any]) -> Optional[str]:
        bound = params.get(SEND_KEY)
        if not isinstance(bound, Mapping):
            return None
        to, text = bound.get("to"), params.get("text")
        if not isinstance(to, str) or not isinstance(text, str):
            return None
        name = bound.get("name")
        who = f"{name} ({pretty(to)})" if isinstance(name, str) and name else pretty(to)
        return f'Text {who}: "{text[:MAX_SEND_CHARS]}"'

    async def _send(
        self, params: Mapping[str, Any], user_id: str, *, approved: bool
    ) -> dict[str, Any]:
        if not approved:
            return _refused("A text is sent only once its card is allowed.", "not_approved")
        if autopilot.TARGET.get() is not None:
            return _refused("In a text autopilot run the only text is imessage.reply.", "autopilot_run")
        bound = params.get(SEND_KEY)
        to = bound.get("to") if isinstance(bound, Mapping) else None
        if not isinstance(bound, Mapping) or not isinstance(to, str) or normalize_handle(to) != to:
            return _refused("This text has no recipient of Crawler's own lookup.", "recipient")
        text, err = clean_send_text(params.get("text"))
        if err or text is None:
            return _refused(err or "Invalid text.")
        if agent_cancel.is_cancelled(user_id):
            return _refused("You pressed Stop, so nothing was sent.", "cancelled")
        if sys.platform != "darwin":
            return _refused("Texting works only when Crawler runs on a Mac.", "not_mac")
        # ponytail: iMessage only (the fixed script's account); a green-bubble
        # number needs the SMS account, add when someone needs it.
        ok, detail = await send(to, text)
        if not ok:
            return {"ok": False, "error": "Messages didn't send the text. " + detail}
        return {
            "ok": True,
            "sent": True,
            "to": to,
            "name": str(bound.get("name") or ""),
            "chars": len(text),
            "note": "Messages took the text. Whether it was delivered shows in Messages.",
        }

    # -- before the card -------------------------------------------------------

    def precheck(self, params: Mapping[str, Any], user_id: str) -> Optional[dict[str, Any]]:
        if REPLY_KEY in params:
            return _refused("The recipient is Crawler's to fill in, never given.", "recipient")
        extra = sorted(set(params) - _KEYS)
        if extra:
            return _refused(f"Unknown argument(s) for imessage.reply: {', '.join(extra)}.")
        report = autopilot.TARGET.get()
        if report is None or report.user_id != str(user_id):
            return _refused(
                "imessage.reply only answers the text that started a text autopilot run.",
                "no_conversation",
            )
        _text, err = clean_text(params.get("text"))
        if err:
            return _refused(err)
        given = params.get("to")
        if given is not None and normalize_handle(given) != report.sender:
            return _refused("I can only text back the person who texted.", "recipient")
        return None

    def bind(self, params: Mapping[str, Any], user_id: str) -> dict[str, Any]:
        """The card's arguments: the recipient and trigger, from the run."""
        report = autopilot.TARGET.get()
        if report is None or report.user_id != str(user_id):
            return dict(params)
        return {**params, REPLY_KEY: {"to": report.sender, "trigger_id": report.trigger_id}}

    def describe(self, params: Mapping[str, Any], user_id: str) -> Optional[str]:
        bound = params.get(REPLY_KEY)
        to = bound.get("to") if isinstance(bound, Mapping) else None
        text = params.get("text")
        if not isinstance(to, str) or not isinstance(text, str):
            return None
        return f'Text {to} back: "{text[: autopilot.MAX_REPLY_CHARS]}"'

    # -- running ---------------------------------------------------------------

    async def execute(
        self, action: str, params: Mapping[str, Any], user_id: str, *, approved: bool
    ) -> dict[str, Any]:
        if action == "send":
            return await self._send(params, user_id, approved=approved)
        if action != "reply":
            return {"ok": False, "error": f"Unknown action imessage.{action}."}
        if not approved:
            return _refused("A text back runs only once it is allowed.", "not_approved")
        report = autopilot.TARGET.get()
        bound = params.get(REPLY_KEY)
        if report is not None:
            # In the run: the recipient is the run's sender, whatever was sent.
            if report.user_id != str(user_id):
                return _refused("I can only text back the person who texted.", "recipient")
            if isinstance(bound, Mapping) and (
                bound.get("to") != report.sender or bound.get("trigger_id") != report.trigger_id
            ):
                return _refused("I can only text back the person who texted.", "recipient")
            to, trigger_id = report.sender, report.trigger_id
            if len(report.replies) >= autopilot.MAX_REPLIES:
                return _refused("That's enough texts for one run.", "reply_limit")
        elif isinstance(bound, Mapping) and isinstance(bound.get("to"), str):
            to, trigger_id = str(bound["to"]), str(bound.get("trigger_id") or "")
        else:
            return _refused(
                "imessage.reply only answers the text that started a text autopilot run.",
                "no_conversation",
            )
        given = params.get("to")
        if given is not None and normalize_handle(given) != to:
            return _refused("I can only text back the person who texted.", "recipient")
        text, err = clean_text(params.get("text"))
        if err or text is None:
            return _refused(err or "Invalid text.")
        if normalize_handle(to) != to:
            return _refused(
                "That recipient is not a phone number or an email address.", "recipient"
            )
        if not await self._allowed(user_id, trigger_id, to):
            return _refused(
                "That trigger is paused, gone, or no longer lists this person.", "trigger_inactive"
            )
        if agent_cancel.is_cancelled(user_id):
            return _refused("You pressed Stop, so nothing was sent.", "cancelled")
        if sys.platform != "darwin":
            return _refused("Texting back works only when Crawler runs on a Mac.", "not_mac")
        ok, detail = await send(to, text)
        if not ok:
            return {"ok": False, "error": "Messages didn't send the text. " + detail}
        if report is not None:
            report.replies.append(text)
        return {"ok": True, "sent": True, "to": to, "chars": len(text)}

    async def _allowed(self, user_id: str, trigger_id: str, to: str) -> bool:
        """The trigger is the owner's, active, an iMessage trigger, and still
        lists *to* (or is "Ask me about every text")."""
        from models.event_trigger import EventTrigger

        if self._session_factory is None:
            return False
        try:
            async with self._session_factory() as session:
                row = await session.get(EventTrigger, uuid.UUID(trigger_id))
        except (TypeError, ValueError):
            return False
        return (
            row is not None
            and str(row.user_id) == str(user_id)
            and row.status == "active"
            and row.source == autopilot.IMESSAGE
            and autopilot.listens_to(row.filters, to)
        )


async def people() -> Optional[list[tuple[str, str]]]:
    """(name, handle) of everyone Messages lists, or None when Messages
    cannot be asked (no permission yet, not signed in, an answer that does
    not add up)."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            OSASCRIPT,
            "-e",
            PEOPLE_SCRIPT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=LOOKUP_TIMEOUT_S)
    except (OSError, asyncio.TimeoutError) as exc:
        if proc is not None and proc.returncode is None:
            proc.kill()
        logger.warning("imessage_lookup_failed", error_type=type(exc).__name__)
        return None
    lines = (out or b"").decode("utf-8", "replace").rstrip("\n").split("\n")
    count = int(lines[0]) if lines[0].isdigit() else -1
    if proc.returncode != 0 or count < 0 or len(lines) != 1 + 2 * count:
        code = _SCRIPT_ERROR_RE.search(err or b"")
        logger.warning(
            "imessage_lookup_failed",
            returncode=proc.returncode,
            lines=len(lines),
            script_error=int(code.group(1)) if code else None,
        )
        return None
    return list(zip(lines[1 : 1 + count], lines[1 + count :], strict=True))


async def send(to: str, text: str) -> tuple[bool, str]:
    """Run the fixed script with *to* and *text* as its argv (after ``--``,
    so neither is read as an option). (sent, short error)."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            OSASCRIPT,
            "-e",
            SCRIPT,
            "--",
            to,
            text,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=SEND_TIMEOUT_S)
    except (OSError, asyncio.TimeoutError) as exc:
        if proc is not None and proc.returncode is None:
            proc.kill()
        logger.warning("imessage_send_failed", error_type=type(exc).__name__)
        return (
            False,
            "Check that Crawler may control Messages (System Settings, Privacy & Security, Automation).",
        )
    if proc.returncode != 0:
        logger.warning("imessage_send_failed", returncode=proc.returncode, chars=len(err or b""))
        return False, "Check that Messages is signed in and Crawler may control it."
    return True, ""
