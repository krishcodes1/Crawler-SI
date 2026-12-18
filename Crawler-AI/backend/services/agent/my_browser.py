"""The policy and the executor's side of "Use my browser": which desktop.act
steps in the owner's own browser run without a card, which browser that is
for this owner, and the one checkout card's spending limit and purchase rows.

Why it exists: the owner asked for Crawler to do web tasks in their real,
signed-in browser "without too much user input". With the switch on, in a
turn the owner started (never an unattended run: the fence keeps every
desktop tool out of those, and the runtime asks ``covers`` only when the run
is attended), a step in the chosen browser runs with no card unless it is:

- on a sensitive site (services/security/sensitive_hosts.py: banks, card
  issuers, brokers, crypto, payments, email and sign-in accounts, password
  managers, government, health, Crawler's own pages): every step asks.
  The one exception is a webmail inbox (``WEBMAIL_HOSTS``): the owner asked
  for an email to be written there, so opening it, Compose, typing the
  address, subject and body, the Attach button and scrolling run with no
  card (an attached file sits in the owner's own draft until Send), while
  sending and anything that deletes, archives, forwards, files mail away or
  opens settings or filters (``_MAIL_RISK_WORDS``) still asks;
- a step that places an order, pays or subscribes (the toolkit's checkout
  facts): ONE checkout card with the total and item lines read from the
  page, and only within the daily spending limit (``limit_refusal``; the
  purchase caps of "Buy things for me"), re-checked at the click, with the
  purchase rows the checkout guard keeps (services/tools/browser/checkout/
  ledger.py);
- a send, post or reply on a mail, chat or social site (by its host or a
  window titled like Telegram or Slack), Enter there, or a line break typed
  there;
- a download or an upload (words on the control, or a shortcut with Cmd,
  Ctrl or Alt: Cmd+S saves, Cmd+O opens a file, Cmd+W closes a tab; only
  Cmd+Shift+G, "Go to folder" in a file window, runs with no card);
- a click by screen position or on a control with no name.

Password and card fields are never typed into (the toolkit refuses). The
runtime adds what holds for every unasked act: never on tainted arguments,
never after a flagged result this turn, never past a call check that asks
for a card. Every act is audited (``approval: "my_browser"`` on its rows).

Connects to: services/agent/runtime.py (``covers``, via ``_weekly_run``),
services/agent/tool_registry.py (``MyBrowserDesktop``: the desktop tool's
calls and binds), services/tools/computer/toolkit.py (browser mode).
"""

from __future__ import annotations

import asyncio
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Mapping, Optional

import structlog

from services import capabilities
from services.capabilities.my_browser import KEY
from services.security.sensitive_hosts import sends_as_owner, sensitive_reason
from services.tools.browser.checkout.amounts import fmt_usd
from services.tools.computer import keys as keymod
from services.tools.computer import my_browser as web
from services.tools.computer import rules
from services.tools.computer.toolkit import CARD_KEY, ComputerToolkit

logger = structlog.get_logger(__name__)

# What an unasked act's audit rows say ran it.
VIA = "my_browser"
# What the purchase rows say paid: the card the shop keeps for the owner.
METHOD = "my_browser"
# Words on a control that download or upload a file.
_FILE_WORDS = re.compile(
    r"\b(?:download\w*|export\w*|save\s+as|upload\w*|attach\w*|choose\s+files?|browse\s+files?"
    r"|import)\b",
    re.IGNORECASE,
)
# Words on a control that send something in the owner's name.
_SEND_WORDS = re.compile(
    r"\b(?:send|post|repl(?:y|ies)|comment|tweet|re-?tweet|re-?post|share|publish|message"
    r"|submit|forward|invite)\b",
    re.IGNORECASE,
)
# Webmail inboxes: routine writing steps run with no card (see above).
WEBMAIL_HOSTS = frozenset(
    {
        "mail.google.com",
        "outlook.live.com",
        "outlook.office.com",
        "outlook.office365.com",
        "mail.yahoo.com",
        "mail.proton.me",
        "app.fastmail.com",
    }
)
# Words on a webmail control that change, move or give away mail, or open
# its settings: always a card there.
_MAIL_RISK_WORDS = re.compile(
    r"\b(?:delet\w*|trash|bin|archiv\w*|spam|junk|report\w*|block\w*|settings?|filters?"
    r"|forward\w*|unsubscrib\w*|move\w*|labels?|mark\w*|mute\w*|empty|discard\w*|accounts?"
    r"|sign\s*out|log\s*out|passwords?|rules?|vacation|auto-?reply|imap|pop)\b",
    re.IGNORECASE,
)
_BLOCKED_MODIFIERS = frozenset({"cmd", "ctrl", "alt", "win"})
# The one shortcut with Cmd that runs with no card: "Go to folder" in a file
# window (on a page: find the previous match). It opens a box to type a path
# into and changes nothing itself.
_GO_TO_FOLDER = (frozenset({"cmd", "shift"}), "g")
# Attaching in webmail sends nothing: the file sits in the owner's own draft
# until Send, which keeps its card.
# The whole name, so "Download all attachments" still asks.
_ATTACH_BUTTON = re.compile(r"\s*attach(?:\s+(?:a\s+)?files?)?\s*", re.IGNORECASE)
_OFF = (
    "Opening pages in your own browser needs 'Use my browser' on (Settings, under "
    "Permissions). Use the browser tools for this page instead."
)

CapabilityGate = Callable[[], Awaitable[Mapping[str, Any]]]


def _page(arguments: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    screen = arguments.get(CARD_KEY)
    screen = screen if isinstance(screen, Mapping) else {}
    page = screen.get("web")
    return screen, page if isinstance(page, Mapping) else {}


def checkout_of(arguments: Any) -> Optional[Mapping[str, Any]]:
    """The checkout facts a bound desktop.act carries (an order step in the
    owner's browser), or None."""
    if not isinstance(arguments, Mapping):
        return None
    checkout = _page(arguments)[1].get("checkout")
    return checkout if isinstance(checkout, Mapping) else None


def covers(arguments: Any) -> bool:
    """Whether a bound desktop.act (as its card would store it) may run in
    the owner's browser with no card: see the module's list of what keeps
    one. Anything it cannot read keeps the card."""
    if not isinstance(arguments, Mapping):
        return False
    screen, page = _page(arguments)
    browser = page.get("browser")
    if not isinstance(browser, str) or web.by_app(browser) is None:
        return False
    action = arguments.get("action")
    if action in ("open_app", "focus_window"):
        # The toolkit writes web facts for these only when they name the browser.
        return True
    host = page.get("host")
    if not isinstance(host, str) or not host:
        return False
    mail = host.lower() in WEBMAIL_HOSTS
    if sensitive_reason(host) and not mail:
        return False
    if page.get("checkout") is not None:
        return False
    if action == "open_url":
        url = str(arguments.get("url") or "").lower()
        return not (mail and _MAIL_RISK_WORDS.search(url.replace("/", " ").replace("#", " ")))
    app = screen.get("app")
    if not isinstance(app, str) or not rules.same_app(app, browser):
        return False
    title = str(page.get("title") or "")
    if rules.crawler_window(title):
        return False
    social = sends_as_owner(host) or rules.chat_window(title) is not None
    if action == "scroll":
        return True
    if action == "type":
        text = arguments.get("text")
        # A line break in a mail body is a new line; in a chat it sends.
        return isinstance(text, str) and not (
            social and not mail and ("\n" in text or "\r" in text)
        )
    if action == "key":
        try:
            combo = keymod.parse_combo(arguments.get("keys"))
        except keymod.KeyComboError:
            return False
        if (frozenset(combo.modifiers), combo.key) == _GO_TO_FOLDER:
            return True
        if combo.modifiers & _BLOCKED_MODIFIERS:
            return False
        return not (social and not mail and combo.key == "enter")
    if action in ("click", "double_click"):
        target = screen.get("target")
        name = str(target.get("name") or "") if isinstance(target, Mapping) else ""
        if not isinstance(arguments.get("ref"), str) or not name.strip():
            return False
        if _FILE_WORDS.search(name) and not (mail and _ATTACH_BUTTON.fullmatch(name)):
            return False
        if mail and _MAIL_RISK_WORDS.search(name):
            return False
        return not (social and _SEND_WORDS.search(name))
    return False


def _ledger(session_factory: Callable[[], Any]) -> Any:
    # Imported here: the ledger reads the audit model, which needs the app's
    # settings; the runtime imports this module before they are loaded.
    from services.tools.browser.checkout.ledger import PurchaseLedger

    return PurchaseLedger(session_factory)


def _refusal(rule: str, message: str) -> dict[str, Any]:
    return {"ok": False, "refused": True, "rule": rule, "error": message, "reason": message}


class MyBrowserDesktop:
    """The executor's side of the desktop tool with "Use my browser": names
    the owner's chosen browser to the computer toolkit for every call and
    bind (None while the switch is off, for anyone but the owner, or when the
    browser is not one Crawler knows), refuses an order card past the
    spending limit, and keeps the purchase rows of an approved order step."""

    def __init__(
        self,
        computer: ComputerToolkit,
        *,
        capability_gate: Optional[CapabilityGate],
        session_factory: Optional[Callable[[], Any]],
    ) -> None:
        self._computer = computer
        self._gate = capability_gate
        self._session_factory = session_factory

    async def _statuses(self) -> Mapping[str, Any]:
        if self._gate is None:
            return {}
        try:
            return await self._gate()
        except Exception as exc:
            logger.warning("my_browser_gate_unreadable", error_type=type(exc).__name__)
            return {}

    async def _owner(self, user_id: str) -> bool:
        """Whether *user_id* is the owner. Unwired (no database: unit tests
        of one person) there is no one else."""
        if self._session_factory is None:
            return True
        from models.user import User  # here: models need the app's settings loaded

        try:
            async with self._session_factory() as session:
                row = await session.get(User, uuid.UUID(str(user_id)))
        except Exception as exc:
            logger.warning("my_browser_owner_unreadable", error_type=type(exc).__name__)
            return False
        return bool(row is not None and row.is_admin)

    async def browser_for(
        self, user_id: str, params: Any = None, *, observing: bool = False
    ) -> Optional[str]:
        """The app name of the owner's browser for this step while "Use my
        browser" is on and *user_id* is the owner; None otherwise. It is the
        browser the step is in when Crawler knows it (``browser_in``: the
        owner said "using my chrome browser" with Arc chosen, and every step
        asked), else the one they chose. Every rule of ``covers`` holds in
        each of them."""
        status = (await self._statuses()).get(KEY)
        if getattr(status, "effective", None) != "on" or not await self._owner(user_id):
            return None
        here = await asyncio.to_thread(
            self._computer.browser_in, user_id, params, observing=observing
        )
        if here is not None:
            return here
        settings = getattr(status, "settings", None) or {}
        spec = await asyncio.to_thread(web.resolve, settings.get("browser"))
        return spec.app if spec is not None else None

    async def execute(
        self, family: str, params: Any, user_id: str, approved: bool
    ) -> dict[str, Any]:
        browser = await self.browser_for(user_id, params, observing=family == "observe")
        checkout = checkout_of(params) if family == "act" and approved else None
        if checkout is None:
            return await self._computer.execute(
                family, params, user_id=user_id, approved=approved, browser=browser
            )
        return await self._place_order(params, user_id, browser, checkout)

    async def bind(self, arguments: Mapping[str, Any], user_id: str) -> dict[str, Any]:
        """The card's arguments (``ComputerToolkit.bind`` with the browser),
        or a refusal: open_url with the switch off, an order step whose total
        cannot be read or is over a spending limit."""
        browser = await self.browser_for(user_id, arguments)
        if arguments.get("action") == "open_url" and browser is None:
            return _refusal("my_browser_off", _OFF)
        bound = self._computer.bind(arguments, user_id=user_id, browser=browser)
        checkout = checkout_of(bound)
        if checkout is not None:
            refusal = await self.limit_refusal(checkout, user_id)
            if refusal is not None:
                return refusal
        return bound

    async def _caps(self) -> tuple[Decimal, Decimal]:
        """(per purchase, per day) in USD: the owner's limits of "Buy things
        for me", or their defaults."""
        status = (await self._statuses()).get("purchases")
        settings = {
            **capabilities.settings_defaults("purchases"),
            **(getattr(status, "settings", None) or {}),
        }
        return (
            Decimal(str(settings["per_purchase_cap_usd"])),
            Decimal(str(settings["per_day_cap_usd"])),
        )

    async def limit_refusal(
        self, checkout: Mapping[str, Any], user_id: str
    ) -> Optional[dict[str, Any]]:
        """None when an order step may get its card (and, at the click, be
        placed): the page showed a total in US dollars within the per-purchase
        and the daily limit, or showed no price at all (a free booking: one
        plain card). Fails closed when the total or what was spent cannot
        be read."""
        raw = checkout.get("amount_usd")
        if raw is None:
            if not checkout.get("priced") and not checkout.get("total"):
                return None
            return _refusal(
                "purchase_total_unknown",
                "I couldn't read this order's total in US dollars on the page, so I won't "
                "place it. You can place it yourself.",
            )
        try:
            amount = Decimal(str(raw))
            per_purchase, per_day = await self._caps()
        except (InvalidOperation, KeyError, ValueError) as exc:
            logger.warning("my_browser_caps_unreadable", error_type=type(exc).__name__)
            return _refusal(
                "check_failed",
                "I couldn't check your spending limits, so I won't place this order.",
            )
        if amount > per_purchase:
            return _refusal(
                "over_cap",
                f"This order is ${fmt_usd(amount)}, over your limit of ${fmt_usd(per_purchase)} "
                "per purchase, so I won't place it. You can place it yourself, or change the "
                "limit in Settings, under Permissions.",
            )
        spent = await self._spent(user_id)
        if spent is None:
            return _refusal(
                "check_failed",
                "I couldn't check what was spent today, so I won't place this order.",
            )
        if amount + spent > per_day:
            return _refusal(
                "over_daily_cap",
                f"This order is ${fmt_usd(amount)} and ${fmt_usd(spent)} was spent in the last "
                f"24 hours, over your daily limit of ${fmt_usd(per_day)}, so I won't place it. "
                "You can place it yourself, or change the limit in Settings, under Permissions.",
            )
        return None

    async def _spent(self, user_id: str) -> Optional[Decimal]:
        if self._session_factory is None:
            return None
        try:
            return Decimal(await _ledger(self._session_factory).spent_last_24h(user_id))
        except Exception as exc:
            logger.warning("my_browser_spent_unreadable", error_type=type(exc).__name__)
            return None

    async def _place_order(
        self,
        params: Mapping[str, Any],
        user_id: str,
        browser: Optional[str],
        checkout: Mapping[str, Any],
    ) -> dict[str, Any]:
        """The approved order step: the limits again, a ``purchase_approved``
        row before the click (it counts against the daily limit until its
        outcome is on the record), the click (the toolkit re-reads the page's
        total first), then the outcome row."""
        refusal = await self.limit_refusal(checkout, user_id)
        if refusal is not None:
            return refusal
        raw = checkout.get("amount_usd")
        if raw is None:  # a step that showed nothing to pay: no purchase row
            return await self._computer.execute(
                "act", params, user_id=user_id, approved=True, browser=browser
            )
        amount = Decimal(str(raw))
        checkout_id = str(checkout.get("id") or uuid.uuid4().hex)
        row: dict[str, Any] = {
            "merchant": str(_page(params)[1].get("host") or ""),
            "amount_usd": amount,
            "currency": "USD",
            "items": len(checkout.get("items") or ()),
            "task_id": checkout_id,
            "checkout_id": checkout_id,
            "method": METHOD,
        }
        assert self._session_factory is not None  # limit_refusal refused without one
        ledger = _ledger(self._session_factory)
        try:
            await ledger.record(user_id, "purchase_approved", **row)
        except Exception as exc:
            logger.warning("my_browser_purchase_row_failed", error_type=type(exc).__name__)
            return _refusal(
                "check_failed",
                "I couldn't write this order to Crawler's record first, so it was not placed.",
            )
        result = await self._computer.execute(
            "act", params, user_id=user_id, approved=True, browser=browser
        )
        if result.get("ok"):
            event, reason = "purchase_completed", None
        elif result.get("refused"):
            event, reason = "purchase_refused", str(result.get("rule") or "refused")
        else:  # it may or may not have been clicked: counts, as the checkout guard's does
            event, reason = "purchase_refused", "submit_failed"
        try:
            await ledger.record(user_id, event, reason=reason, **row)
        except Exception as exc:
            logger.warning("my_browser_purchase_row_failed", error_type=type(exc).__name__)
        return result
