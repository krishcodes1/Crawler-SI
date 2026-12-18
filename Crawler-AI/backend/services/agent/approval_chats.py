"""Keeps Crawler from approving its own cards in the chat apps the owner
approves them in: while any approval card waits, the computer toolkit refuses
desktop input into the Telegram and Slack apps (and a window titled like them,
``rules.chat_app`` / ``rules.chat_window``), and the browser toolkits refuse
clicks and typing on Telegram's and Slack's web pages (``chat_site``), with
one fixed sentence under rule ``approval_waiting``. Reading and screenshots
stay allowed.

Why it exists: an Approve tap in Telegram or Slack comes from the owner's own
account, so a click Crawler made there (a prompt-injected ``desktop.act``, or
``browser.act`` / a ``browser.read`` click on Telegram Web or a Slack page in
Crawler's own browser) would approve a card as if the owner had. The pending
lookup is the approval store's per-user ``list_pending``, asked when the act
runs; one that is missing or fails counts as a card waiting, so the rule fails
closed.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional, Sequence
from urllib.parse import urlsplit

import structlog

logger = structlog.get_logger(__name__)

RULE = "approval_waiting"

# The approval store's list_pending: the cards waiting for one user.
PendingLookup = Callable[[str], Awaitable[Sequence[Any]]]

# Domain -> the chat it serves, matched on the domain and every subdomain
# (web.telegram.org, app.slack.com, <workspace>.slack.com).
_SITES = {"telegram.org": "Telegram", "slack.com": "Slack"}


def message(chat: str) -> str:
    """The refusal, fixed text: the model gets it as the tool result and may
    pass it on to the owner as it is."""
    return (
        f"I can't click or type in {chat} while an approval is waiting, "
        "so an approval can only come from you."
    )


def chat_site(url: str) -> Optional[str]:
    """The chat whose web page *url* (or origin) is, or None. Only the host
    counts, so a look-alike (``slack.com.evil.example``) or an address that
    merely mentions one in its path or query is not one."""
    try:
        host = (urlsplit(str(url)).hostname or "").rstrip(".")
    except ValueError:
        return None
    for domain, chat in _SITES.items():
        if host == domain or host.endswith("." + domain):
            return chat
    return None


async def waiting(pending: Optional[PendingLookup], user_id: str) -> bool:
    """Whether *user_id* has any approval card waiting. No lookup, or one
    that fails, counts as yes: the act is refused rather than guessed."""
    if pending is None:
        return True
    try:
        return bool(await pending(user_id))
    except Exception as exc:
        logger.warning("approval_lookup_failed", error_type=type(exc).__name__)
        return True
