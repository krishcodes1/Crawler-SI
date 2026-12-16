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
"""

from __future__ import annotations

import asyncio
import re
import sys
import uuid
from typing import Any, Callable, Mapping, Optional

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


class IMessageToolkit:
    """``imessage.reply`` for the executor. ``session_factory`` reads the
    trigger an approved card was made for."""

    def __init__(self, session_factory: Optional[Callable[[], Any]] = None) -> None:
        self._session_factory = session_factory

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
        lists *to*."""
        from models.event_trigger import EventTrigger

        if self._session_factory is None:
            return False
        try:
            async with self._session_factory() as session:
                row = await session.get(EventTrigger, uuid.UUID(trigger_id))
        except (TypeError, ValueError):
            return False
        senders = (row.filters or {}).get("senders") if row is not None else None
        return (
            row is not None
            and str(row.user_id) == str(user_id)
            and row.status == "active"
            and row.source == autopilot.IMESSAGE
            and isinstance(senders, list)
            and to in senders
        )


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
