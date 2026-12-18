"""Implements desktop.observe and desktop.act: the agent reads the front window
as an outline with refs, then clicks, types, presses keys, scrolls, opens apps
and switches windows through a ComputerBackend.

Why it exists: This is the most dangerous capability Crawler has, so every hard
rule lives here, between the model and the backend: the cancel flag, blocked
apps and key combos, secure (password) fields, payment forms, and "only the app
you last looked at". Static rules run before the backend is called at all; the
rules that need live facts read the screen first and still refuse before any
input is sent. Every failure comes back as a result, never an exception.

Results (spec §3):

- observe outline → ``{ok, frontmost_app, app, window_title, outline: [lines],
  refs: int, truncated, secure_fields_redacted[, image | image_error]}``
- observe apps → ``{ok, frontmost_app, window_title, apps: [{name, pid, active}]}``
- observe windows → ``{ok, frontmost_app, window_title, windows: [{app, title, index}]}``
- act → ``{ok: True, did: "click button \\"Send\\" in Mail", then: <outline result>}``
- refusal → ``{ok: False, refused: True, rule, error}``; other failures
  ``{ok: False, error[, stale_ref | needs_observe | needs_permission]}``.

Refs (``d1``, ``d2`` …) belong to one user and last until that user's next
outline, which every observe outline and every act's ``then`` produces.
Numbering carries on across outlines, so a stale ref is refused as unknown
instead of silently naming a different element.

An approval card is tied to the screen it was made from: ``bind`` stores the
app and the outline's id with the parked call (under ``CARD_KEY``), and an
approved act runs only while that screen holds (rule ``screen_changed``) and
only with that tie (rule ``unbound_approval``). When another app took the front
while the card waited (the Approve tap itself, on this computer), the approved
act brings its app forward before the live rules run (``_bring_forward``).
An act a weekly app approval runs (``WEEKLY_MARK`` on its screen) had no tap
before it, so the owner may be typing anywhere: it never brings its app
forward, and it switches apps only while the app in front is not one where
they may be typing a password (``_check_front_free``).

The owner takes over by moving the mouse: within one turn (``cancel.watching``
mark), an act whose pointer is more than TAKEOVER_SLACK points from where
Crawler's previous act left it is refused (rule ``owner_took_over``) and the
turn is stopped, so the model does not try again. The first act of a turn, and
an approved one (it runs as its own work, after the owner's tap), has nothing
to compare with.

While the owner has any approval card waiting, no input goes into the Telegram
or Slack app, nor into a window titled like Telegram Web or Slack (rule
``approval_waiting``, services.agent.approval_chats): an Approve tap there is
the owner's. The cards are looked up when an act runs, not before its card.

Browser mode ("Use my browser", services/capabilities/my_browser.py): when the
executor names the owner's chosen browser (``browser``) and the outlined app is
that browser, the outline is the page only (``build_web_outline``: controls,
headings, prices and short text near controls, capped at WEB_MAX_CHARS), the
page settles before it is read, and the snapshot keeps the active tab's
address and the page's money lines. ``open_url`` opens a page there in a new
tab. ``bind`` adds what the runtime's policy reads (``web``: the browser, the
host, and for a step that places an order the checkout facts: total and item
lines read from the page). An act there refuses when the tab moved to another
site since the outline (rule ``page_changed``), and an approved order step
refuses when the page's total changed since the card (rule ``order_changed``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
import secrets
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional

import structlog

from services.agent import approval_chats
from services.agent import cancel as agent_cancel
from services.tools.browser.checkout import markers
from services.tools.browser.checkout.amounts import fmt_usd, usd
from services.tools.computer import keys as keymod
from services.tools.computer import my_browser as web
from services.tools.computer import rules
from services.tools.computer.backend import (
    AppNotFoundError,
    BackendUnavailableError,
    BlockedTargetError,
    ComputerBackend,
    CoveredTargetError,
    ElementGoneError,
    ElevatedTargetError,
    FocusElsewhereError,
    FocusUnknownError,
    KeyCombo,
    Node,
    Point,
    SecureTargetError,
)
from services.tools.computer.outline import (
    DEFAULT_MAX_CHARS,
    MAX_CHARS_LIMIT,
    MIN_MAX_CHARS,
    WEB_MAX_CHARS,
    build_outline,
    build_web_outline,
    clean_text,
    page_texts,
    web_area,
)

logger = structlog.get_logger(__name__)

CancelFlag = Callable[[str], bool]
# Returns a JPEG/PNG data URL of the screen for the model, or None.
ImageSource = Callable[[], Optional[str]]

MAX_TEXT_CHARS = 2000
SCROLL_AMOUNT = 5
MAX_NODES = 3000
MAX_LIST_ITEMS = 100
MAX_COORD = 100_000
MAX_WINDOW_INDEX = 50
# How long an approved act waits for its app to come back to the front
# (``ComputerToolkit._bring_forward``), how often it looks, and how many
# times it asks: macOS can ignore a background process's first request (seen
# on a real Mac, where the second one worked).
BRING_FORWARD_WAIT_S = 1.0
BRING_FORWARD_ATTEMPTS = 2
_BRING_FORWARD_POLL_S = 0.05
# After an act, its fresh outline is read once the app has settled
# (``ComputerToolkit._settle``): the front window is read every
# SETTLE_POLL_S until two reads in a row match, for at most SETTLE_MAX_S or
# SETTLE_MAX_READS reads. After open_app or focus_window it first waits for
# that app to be in front with a window (up to OPEN_SETTLE_MAX_S) and never
# settles sooner than SETTLE_MIN_AFTER_OPEN_S: an app's first sheet
# ("What's New") often slides in a moment after its window.
SETTLE_POLL_S = 0.2
SETTLE_MAX_S = 1.5
SETTLE_MAX_READS = 6
OPEN_SETTLE_MAX_S = 3.0
SETTLE_MIN_AFTER_OPEN_S = 0.8
# Nodes a settle read compares (role, name, hidden), from the top.
_SETTLE_PRINT_NODES = 400
# The pause between reads; tests swap it out.
_pause: Callable[[float], None] = time.sleep
# What sits over a window and asks to be dealt with first; listed at the top
# of the outline with a note (``_modal_first``).
MODAL_ROLES = frozenset({"sheet", "dialog", "alert", "popover"})
# Most of an app's other windows an outline lists.
MAX_WINDOWS_LISTED = 8
_CHECK_MAX_CHARS = 200_000
_CHECK_MAX_LINES = 5000
# Web content in a browser nests deeply; the payment scan must reach it.
_CHECK_MAX_DEPTH = 200
_LABEL_CHARS = 60
# How far (screen points) the pointer may sit from where Crawler's last act
# left it before the owner counts as having taken over.
TAKEOVER_SLACK = 8
_TOOK_OVER = "You moved the mouse, so I stopped. Say 'continue' when you want me to carry on."
_LOG_DETAIL_CHARS = 200

OBSERVE_ACTIONS: tuple[str, ...] = ("outline", "apps", "windows")
ACT_ACTIONS: tuple[str, ...] = (
    "click",
    "double_click",
    "type",
    "key",
    "scroll",
    "open_app",
    "focus_window",
    "open_url",
)
_OBSERVE_PARAMS = frozenset({"action", "app", "max_chars", "for_model_image"})
_ACT_PARAMS: dict[str, frozenset[str]] = {
    "click": frozenset({"action", "ref", "x", "y"}),
    "double_click": frozenset({"action", "ref", "x", "y"}),
    "type": frozenset({"action", "text", "ref"}),
    "key": frozenset({"action", "keys"}),
    "scroll": frozenset({"action", "direction"}),
    "open_app": frozenset({"action", "app"}),
    "focus_window": frozenset({"action", "app", "index"}),
    "open_url": frozenset({"action", "url"}),
}
_APP_ACTIONS = frozenset({"open_app", "focus_window"})
# Acts that need no outline first: they bring an app (or a page) forward.
_OPENS = _APP_ACTIONS | {"open_url"}
# Browser mode: how long a page may take to settle after an act.
WEB_SETTLE_MAX_S = 3.0
# Reads of a page before its outline, waiting for it to stop changing.
WEB_STABLE_READS = 3
_MY_BROWSER_OFF = (
    "open_url works only with 'Use my browser' on (Settings, under Permissions). "
    "Use the browser tools for this page instead."
)
_REF = re.compile(r"d[1-9]\d{0,8}")
# An app's name, not a path, URL or command-line flag.
_APP_NAME = re.compile(r"(?![.\-])[\w .&'()+,!\-]{1,100}")

_UNAVAILABLE = "Controlling this computer is not available here"
_NO_PERMISSION = (
    "The operating system has not given Crawler permission to control this computer "
    "(Accessibility). The owner can grant it in Settings → Permissions."
)
_OWNER_STEP = "The owner can do this step themselves."
# The keyboard is not where Crawler put it, so it stopped typing. Said so the
# model tells the owner and stops, instead of looking again and asking again.
_KEYBOARD_ELSEWHERE = (
    "Crawler stopped typing: something else on this computer has the keyboard (a system "
    "dialog, another app's pop-up or the lock screen), so it could not tell where the text "
    "would go. This is not fixed by trying again: do not type this again and do not ask for "
    "approval again in this turn. Tell the owner that something on the screen is in the way, "
    "and that they can close it and ask again, or do this step themselves."
)
# The same advice as an approval card puts it to the owner (the model reads
# _OWNER_STEP, where "you" would read as the model itself).
_OWNER_STEP_CARD = "You can do this step yourself."
# Names of keys as a card shows them, the way keyboards print them.
_KEY_WORDS = {
    "cmd": "Cmd",
    "ctrl": "Ctrl",
    "alt": "Alt",
    "shift": "Shift",
    "win": "Win",
    "enter": "Enter",
    "tab": "Tab",
    "space": "Space",
    "escape": "Esc",
    "backspace": "Backspace",
    "delete": "Delete",
    "up": "Up Arrow",
    "down": "Down Arrow",
    "left": "Left Arrow",
    "right": "Right Arrow",
    "home": "Home",
    "end": "End",
    "pageup": "Page Up",
    "pagedown": "Page Down",
    "insert": "Insert",
    "plus": "Plus",
}

# The reserved desktop.act argument an approval card's screen is stored
# under (see ``ComputerToolkit.bind``). No action takes it, so a call that
# carries it is refused before any card; only an approved act reads it.
CARD_KEY = "_screen"
# Set on that screen by the runtime (never by ``bind``) when a weekly app
# approval runs the act (services.agent.app_approvals): nobody tapped
# anything just before it, so it never takes the front on its own.
WEEKLY_MARK = "weekly"
_SCREEN_CHANGED = "The screen changed since this was approved. Look again first."
_UNBOUND = (
    "This approval does not say which screen it was made for, so nothing was done. "
    "Look again first."
)


class _Refused(Exception):
    """A hard rule said no. Audited with its rule name."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule
        self.message = message


class _Failed(Exception):
    """An ordinary failure whose message is safe to show the model."""

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.extra = extra


@dataclass(frozen=True)
class _Snapshot:
    """What the user's latest outline showed: its app and its refs.
    ``outline`` is the outline's own id, random so that it never repeats,
    not even after a restart (when ref numbering starts over)."""

    app: str
    window_title: str
    refs: Mapping[str, Node]
    outline: str = ""
    # Browser mode: the owner's browser (its app name), the active tab's
    # address when it could be read, and the page's money lines.
    browser: str = ""
    url: str = ""
    money: tuple[str, ...] = ()
    at: float = 0.0  # time.monotonic() when it was read


@dataclass
class _UserState:
    next_ref: int = 1
    snapshot: Optional[_Snapshot] = None
    # (turn mark, pointer) after Crawler's last act in that turn.
    pointer: Optional[tuple[int, Point]] = None


@dataclass(frozen=True)
class _Request:
    """One validated desktop.act call."""

    action: str
    ref: Optional[str] = None
    node: Optional[Node] = None
    point: Optional[Point] = None
    text: str = ""
    combo: Optional[KeyCombo] = None
    direction: str = ""
    app: str = ""
    index: int = 0
    url: str = ""


def _error(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": message, **extra}


def _log_failure(event: str, exc: BaseException, **fields: Any) -> None:
    logger.warning(
        event,
        error_type=type(exc).__name__,
        error=str(exc)[:_LOG_DETAIL_CHARS],
        **fields,
    )


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _label(text: object) -> str:
    """Untrusted text (an app or element name) made safe for one line of an
    approval card or a result sentence."""
    return clean_text(text, _LABEL_CHARS).replace('"', "'")


def _safe_action(value: object) -> str:
    return value if isinstance(value, str) and value in ACT_ACTIONS + OBSERVE_ACTIONS else "?"


def _check_keys(params: Mapping[str, Any], allowed: frozenset[str], tool: str) -> None:
    unknown = sorted(clean_text(k, 30) for k in params if k not in allowed)
    if unknown:
        raise _Failed(
            f"{tool} does not take {', '.join(unknown)} (it takes: {', '.join(sorted(allowed))})."
        )


def _app_arg(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _APP_NAME.fullmatch(value.strip()):
        raise _Failed(f"{what} must be an app's name, such as 'TextEdit' (not a path or a URL).")
    return value.strip()


def _ref_arg(value: Any) -> str:
    if not isinstance(value, str) or not _REF.fullmatch(value.strip()):
        raise _Failed("ref must look like 'd12' (a ref from desktop.observe).")
    return value.strip()


def _coord(value: Any, name: str) -> int:
    if not _is_int(value) or not 0 <= value <= MAX_COORD:
        raise _Failed(f"{name} must be a whole number of screen points, 0 or more (main display).")
    return int(value)


def _max_chars(value: Any) -> int:
    if value is None:
        return DEFAULT_MAX_CHARS
    if not _is_int(value):
        raise _Failed(f"max_chars must be a whole number (at most {MAX_CHARS_LIMIT}).")
    return max(MIN_MAX_CHARS, min(int(value), MAX_CHARS_LIMIT))


def _parse_act(params: Mapping[str, Any]) -> _Request:
    """Validate a desktop.act call's arguments. Touches nothing."""
    action = params.get("action")
    if not isinstance(action, str) or action not in ACT_ACTIONS:
        raise _Failed(f"action must be one of: {', '.join(ACT_ACTIONS)}.")
    _check_keys(params, _ACT_PARAMS[action], f"desktop.act {action}")
    if action in ("click", "double_click"):
        ref, x, y = params.get("ref"), params.get("x"), params.get("y")
        if ref is not None:
            if x is not None or y is not None:
                raise _Failed("Give either ref or x and y, not both.")
            return _Request(action, ref=_ref_arg(ref))
        if x is None or y is None:
            raise _Failed(
                f"{action} needs a ref from desktop.observe (or x and y when no ref exists)."
            )
        return _Request(action, point=(_coord(x, "x"), _coord(y, "y")))
    if action == "type":
        text = params.get("text")
        if not isinstance(text, str) or not text:
            raise _Failed(f"type needs text (1 to {MAX_TEXT_CHARS} characters).")
        if len(text) > MAX_TEXT_CHARS:
            raise _Failed(f"text is too long ({len(text)} characters; at most {MAX_TEXT_CHARS}).")
        if any(unicodedata.category(ch) == "Cc" and ch not in "\n\t" for ch in text):
            raise _Failed("text may not contain control characters other than newlines and tabs.")
        ref = params.get("ref")
        return _Request(action, text=text, ref=_ref_arg(ref) if ref is not None else None)
    if action == "key":
        try:
            combo = keymod.parse_combo(params.get("keys"))
        except keymod.BlockedKeyError as exc:
            raise _Refused("blocked_key", f"{exc} {_OWNER_STEP}")
        except keymod.KeyComboError as exc:
            raise _Failed(str(exc))
        return _Request(action, combo=combo)
    if action == "scroll":
        direction = params.get("direction")
        if direction not in ("up", "down"):
            raise _Failed("scroll needs direction 'up' or 'down'.")
        return _Request(action, direction=str(direction))
    if action == "open_url":
        try:
            return _Request(action, url=web.check_url(params.get("url")))
        except ValueError as exc:
            raise _Failed(str(exc))
    app = _app_arg(params.get("app"), "app")
    index = params.get("index", 0) if action == "focus_window" else 0
    if not _is_int(index) or not 0 <= index <= MAX_WINDOW_INDEX:
        raise _Failed(
            f"index must be a whole number from 0 (the app's front window) to {MAX_WINDOW_INDEX}."
        )
    return _Request(action, app=app, index=int(index))


def _blocked_message(app: str) -> str:
    return (
        f"Crawler never acts in {app}. Password managers, terminals, system settings, the "
        f"login screen and Crawler itself are off limits. {_OWNER_STEP}"
    )


_SECURE_MESSAGE = f"That is a password field, and Crawler never types into one. {_OWNER_STEP}"


def _chat_rule(app: str, title: str, waiting: bool) -> None:
    """No input into Telegram or Slack (their app, or a window titled like
    them) while an approval card waits: a tap there is the owner's."""
    chat = rules.chat_app(app) or rules.chat_window(title)
    if chat and waiting:
        raise _Refused(approval_chats.RULE, approval_chats.message(chat))


# "Type 42 characters (including 1 line break) " at the start of a sentence.
_TYPED_AMOUNT = re.compile(r"^Type \d+ characters?(?: \(including \d+ line breaks?\))? ")


def _characters(count: int) -> str:
    return "1 character" if count == 1 else f"{count} characters"


def _keys(combo: Any) -> str:
    """A key combo as keyboards print it: "Cmd+Shift+S", "Ctrl+Enter",
    "F5". Falls back to the combo's own text."""
    parts = str(combo).split("+") if combo is not None else []
    if not parts or not all(parts):
        return str(combo)
    return "+".join(_KEY_WORDS.get(p, p.upper() if len(p) <= 3 else p) for p in parts)


def _ordinal(number: int) -> str:
    """2nd, 3rd, 11th..."""
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


# A choice in a list is called by what it shows: Resy's time menu holds menu
# items with no name and the value "6:00 PM". Never a box's own text.
_CALLED_BY_VALUE = frozenset({"menu item", "option", "radio button", "tab", "cell", "row"})


def _called(node: Node) -> str:
    """The node's name, or what a choice with no name shows."""
    if node.name.strip() or node.secure or _role_of(node) not in _CALLED_BY_VALUE:
        return node.name
    return node.value or ""


def _target(node: Node, with_role: bool) -> str:
    role = clean_text(node.role, 30).lower() or "element"
    name = _label(_called(node))
    if name:
        return f'{role} "{name}"' if with_role else f'"{name}"'
    return f"the {role}"


def _facts(request: _Request, app: Optional[str], *, with_role: bool) -> str:
    """What the request does, from facts only (the element's real name and
    role, the app the outline came from, the parsed combo, the character
    count), never from the model's own wording. A ref the latest outline no
    longer holds is said plainly (the thing is no longer on the screen, so
    the act won't run), never shown as the ref itself."""
    where = f" in {_label(app)}" if app else " in the app in front"
    action = request.action
    stale = "no longer on the screen, so this won't run"
    if action in ("click", "double_click"):
        verb = "click" if action == "click" else "double-click"
        if request.ref is not None:
            if request.node is None:
                return f"{verb} something that's {stale}"
            return f"{verb} {_target(request.node, with_role)}{where}"
        x, y = request.point or (0, 0)
        return f"{verb} a spot with no label (screen position {x}, {y}){where}"
    if action == "type":
        amount = _characters(len(request.text))
        breaks = request.text.count("\n")
        if breaks:
            amount += f" (including {breaks} line break{'' if breaks == 1 else 's'})"
        if request.ref is not None:
            if request.node is None:
                return f"type {amount} into a box that's {stale}"
            return f"type {amount} into {_target(request.node, with_role)}{where}"
        return f"type {amount} where the cursor is{where}"
    if action == "key":
        return f"press {_keys(request.combo)}{where}"
    if action == "scroll":
        return f"scroll {request.direction}{where}"
    if action == "open_app":
        return f"open {_label(request.app)}"
    if action == "open_url":
        where = f" in {_label(request.app)}" if request.app else " in your browser"
        return f"open {web.host_of(request.url) or 'a web page'}{where}, in a new tab"
    # index 0 is the app's front window, so index 1 is its 2nd window.
    if request.index:
        return f"switch to the {_ordinal(request.index + 1)} window of {_label(request.app)}"
    return f"switch to {_label(request.app)}"


def _find_handle(nodes: Iterable[Node], handle: Any) -> Optional[Node]:
    if handle is None:
        return None
    stack = list(nodes)
    while stack:
        node = stack.pop()
        try:
            if node.handle is not None and node.handle == handle:
                return node
        except Exception:  # a backend handle that cannot be compared is no match
            pass
        stack.extend(node.children or ())
    return None


def _role_of(node: Node) -> str:
    return clean_text(node.role, 30).lower()


# How long the address read before a menu opened stands for the page under it.
MENU_PAGE_SECONDS = 20.0


def _page_under_menu(
    last: Optional[_Snapshot], browser: str, title: str, nodes: Iterable[Node]
) -> str:
    """The address of the page under an open menu, or "". While a page's own
    menu is open (a time picker) the browser does not answer its scripting,
    so the active tab cannot be asked; on 2026-12-18 that made choosing
    "6:00 PM" on Resy a card of its own. The address read from the same
    browser window (same title) a moment ago stands, and only while a menu
    is on screen: anything else leaves the site unknown, and the card."""
    if last is None or not last.url or last.browser != browser:
        return ""
    if not title.strip() or last.window_title != title:
        return ""
    if time.monotonic() - last.at > MENU_PAGE_SECONDS:
        return ""
    return last.url if any(_role_of(n) in ("menu", "menu item") for n in nodes) else ""


def _modal_first(nodes: list[Node]) -> tuple[list[Node], Optional[Node]]:
    """*nodes* with any sheet, dialog, alert, popover or inner window that
    sits in the window moved to the front of the window's children (so the
    size cap never cuts it off and the model reads it first), and the first
    such node; the window itself when it is a dialog. Nothing moves when
    there is none."""
    if not nodes:
        return nodes, None
    window = nodes[0]
    if _role_of(window) in MODAL_ROLES:
        return nodes, window
    children = tuple(window.children or ())
    first = [c for c in children if _role_of(c) in MODAL_ROLES or _role_of(c) == "window"]
    if not first:
        return nodes, None
    chosen = {id(c) for c in first}
    rest = [c for c in children if id(c) not in chosen]
    return [dataclasses.replace(window, children=(*first, *rest)), *nodes[1:]], first[0]


def _fingerprint(nodes: Iterable[Node]) -> tuple[tuple[str, str, bool], ...]:
    """What a settle read compares: each node's role, name and hidden flag,
    depth first, from the top (values are left out: a caret or a counter is
    not the window changing)."""
    out: list[tuple[str, str, bool]] = []
    stack = list(reversed(list(nodes)))
    while stack and len(out) < _SETTLE_PRINT_NODES:
        node = stack.pop()
        out.append((str(node.role), str(node.name), bool(node.hidden)))
        stack.extend(reversed(tuple(node.children or ())))
    return tuple(out)


def _bound_screen(card: Any) -> Optional[tuple[str, str]]:
    """The (app, outline id) an approval card was made from, as ``bind``
    stored it, or None when *card* is not that."""
    if not isinstance(card, Mapping):
        return None
    app, outline = card.get("app"), card.get("outline")
    if not isinstance(app, str) or not isinstance(outline, str):
        return None
    return app, outline


def _page_roots(nodes: list[Node]) -> list[Node]:
    """The page inside a browser window, or the window when it shows none."""
    area = web_area(nodes)
    return [area] if area is not None else nodes


_ENTER_KEYS = frozenset({"enter", "return"})


def _places_order(params: Mapping[str, Any], node: Optional[Node], snapshot: _Snapshot) -> str:
    """The words of a step on a page in the owner's browser that places an
    order, pays or subscribes ("Place your order"), or "" for any other
    step. A button (or any control but a plain link) by its own words
    (``markers.PURCHASE_RE``; adding to a cart never); a link only when its
    words order by themselves (``markers.link_orders``) and the page shows
    an order total; Enter (a key, or a line break typed) while the page
    shows an order total and a control worded like an order."""
    action = params.get("action")
    total = web.order_total(snapshot.money) is not None
    if action in ("click", "double_click") and node is not None:
        words = clean_text(node.name, 200)
        if not words or markers.adds_to_cart(words):
            return ""
        if _role_of(node) == "link":
            return words if total and markers.link_orders(words) else ""
        return words if markers.PURCHASE_RE.search(words) else ""
    enter = (action == "key" and str(params.get("keys", "")).strip().lower() in _ENTER_KEYS) or (
        action == "type" and "\n" in str(params.get("text", ""))
    )
    if not enter or not total:
        return ""
    for other in snapshot.refs.values():
        words = clean_text(other.name, 200)
        if words and _role_of(other) != "link" and markers.PURCHASE_RE.search(words):
            return words
    return ""


def _web_facts(
    params: Mapping[str, Any],
    snapshot: Optional[_Snapshot],
    node: Optional[Node],
    browser: Optional[str],
) -> Optional[dict[str, Any]]:
    """What a card (or the runtime's no-card policy) knows of a step in the
    owner's chosen *browser*: the browser, the site's host and address, the
    tab's title, and for a step that places an order the checkout facts
    read from the page (``checkout``: its words, the total, the item lines,
    whether the page shows any price, and a random id that pairs the
    purchase rows). None when the step is not in that browser."""
    spec = web.by_app(browser) if browser else None
    if spec is None:
        return None
    action = params.get("action")
    if action == "open_url":
        url = params.get("url")
        url = url.strip() if isinstance(url, str) else ""
        return {
            "browser": spec.app,
            "label": spec.label,
            "url": url[:300],
            "host": web.host_of(url),
        }
    if action in _APP_ACTIONS:
        app = params.get("app")
        if isinstance(app, str) and rules.same_app(app, spec.app):
            return {"browser": spec.app, "label": spec.label}
        return None
    if snapshot is None or not snapshot.browser or not rules.same_app(snapshot.app, spec.app):
        return None
    facts: dict[str, Any] = {
        "browser": spec.app,
        "label": spec.label,
        "url": snapshot.url[:300],
        "host": web.host_of(snapshot.url),
        "title": clean_text(snapshot.window_title, 120),
    }
    words = _places_order(params, node, snapshot)
    if words:
        total = web.order_total(snapshot.money)
        amount = usd(total)
        shown = ""
        if total is not None:
            shown = (
                f"${fmt_usd(amount)}" if amount is not None else f"{total.amount} {total.currency}"
            )
        facts["checkout"] = {
            "id": secrets.token_hex(8),
            "words": words[:120],
            "total": shown,
            "amount_usd": fmt_usd(amount) if amount is not None else None,
            "items": web.order_items(snapshot.money),
            "priced": any(markers.MONEY_RE.search(line) for line in snapshot.money),
        }
    return facts


def _checkout_sentence(page: Mapping[str, Any], checkout: Mapping[str, Any]) -> str:
    """The first words of an order step's card: where, the total and the
    item lines, as the page showed them."""
    where = f"on {page.get('host')} " if page.get("host") else ""
    label = page.get("label") or "your browser"
    total = checkout.get("total")
    if not total:
        return f"Place this order {where}in {label}. No order total was shown on the page."
    items = [str(i) for i in checkout.get("items") or [] if isinstance(i, str)]
    listed = f" ({'; '.join(items)})" if items else ""
    return f"Place this order {where}in {label}: total {total}{listed}."


class ComputerToolkit:
    """desktop.observe / desktop.act over one ComputerBackend.

    ``cancel_flag(user_id)`` is True once the user's turn was stopped
    (``/stop``, the web Stop button); it is checked before every action and
    again just before any input is sent. A flag that raises counts as set.
    ``image_source`` (optional) supplies ``for_model_image`` screenshots;
    whoever wires it is responsible for the ``screen`` capability's gate.
    ``pending_approvals`` is the approval store's ``list_pending``; without
    one every act counts as having a card waiting (approval_chats.waiting).
    """

    def __init__(
        self,
        backend: ComputerBackend,
        *,
        cancel_flag: CancelFlag,
        image_source: Optional[ImageSource] = None,
        pending_approvals: Optional[approval_chats.PendingLookup] = None,
    ) -> None:
        self._backend = backend
        self._cancel_flag = cancel_flag
        self._image_source = image_source
        self._pending_approvals = pending_approvals
        # One desktop: operations run one at a time, whoever asks.
        self._op_lock = threading.Lock()
        # Guards _users only, so describe() never waits for a slow backend call.
        self._state_lock = threading.Lock()
        self._users: dict[str, _UserState] = {}

    # ── public surface ──────────────────────────────────────────────────

    async def execute(
        self,
        action_family: str,
        params: Optional[Mapping[str, Any]],
        *,
        user_id: str,
        approved: bool = False,
        browser: Optional[str] = None,
    ) -> dict[str, Any]:
        """Run ``desktop.observe`` or ``desktop.act``. Never raises.

        ``browser`` is the owner's chosen browser (its app name) while "Use my
        browser" is on for this owner, from the executor; None otherwise.

        ``approved`` means the act comes from an approval card the owner
        accepted (the executor's own flag, never the model's), or from a
        weekly app approval (``WEEKLY_MARK`` on the screen). It then runs
        only with the screen that card was made from under ``CARD_KEY``
        (see ``bind``), and only while that screen holds. An act asks first
        whether any approval card waits (``approval_chats``)."""
        # ponytail: asked once before the act takes the desktop lock, so a
        # card parked in the seconds the act then takes is not seen; ask
        # from the worker thread at the click if that window ever matters.
        waiting = action_family == "act" and await approval_chats.waiting(
            self._pending_approvals, user_id
        )
        return await asyncio.to_thread(
            self._execute, action_family, params, user_id, approved, waiting, browser
        )

    def describe(
        self, params: Optional[Mapping[str, Any]], *, user_id: Optional[str] = None
    ) -> str:
        """The approval-card sentence for a desktop.act call, built from facts:
        ``Click "Send" in Mail``, ``Type into "Subject" in Mail`` (the
        card's one row shows the text, whole),
        ``Press Cmd+S in TextEdit``, ``Open Calculator``. Refs resolve against
        *user_id*'s latest outline. With the screen ``bind`` added, the
        sentence names that screen's app, and a ref resolves only while that
        outline is still the latest, so the card says what the approved act
        would run on. Calls no backend."""
        try:
            params = dict(params or {})
            card = params.pop(CARD_KEY, None)
            request = _parse_act(params)
        except _Refused as refusal:
            # The refusal is written for the model ("Combos with the Fn/Globe
            # key are never sent. The owner can ..."); the card says it to
            # the owner. A blocked key is the only refusal parsing raises.
            if refusal.rule == "blocked_key":
                return f"I won't press shortcuts that use the Fn or Globe key. {_OWNER_STEP_CARD}"
            return f"I won't do this step. {refusal.message.replace(_OWNER_STEP, _OWNER_STEP_CARD)}"
        except _Failed:
            # The parse error is written for the model; the precheck refuses
            # such a call before any card, so this is a fallback only.
            return "I can't do this step as it was asked, so nothing will happen."
        except Exception:
            return "I can't do this step as it was asked, so nothing will happen."
        snapshot = self._snapshot(user_id) if user_id else None
        app = snapshot.app if snapshot else None
        if card is not None:
            bound = _bound_screen(card)
            app = bound[0] if bound else None
            if bound is None or snapshot is None or snapshot.outline != bound[1]:
                snapshot = None
        if request.ref is not None and snapshot is not None:
            request = dataclasses.replace(request, node=snapshot.refs.get(request.ref))
        page = card.get("web") if isinstance(card, Mapping) else None
        if request.action == "open_url" and isinstance(page, Mapping):
            request = dataclasses.replace(request, app=str(page.get("browser") or ""))
        text = _facts(request, app, with_role=False)
        text = text[:1].upper() + text[1:]
        if request.action == "type":
            # 'Type into "Subject" in Mail': the words are the card's one row,
            # whole, so their count is left out. A last line break is Return.
            text = _TYPED_AMOUNT.sub("Type ", text, count=1)
            if request.text.endswith(("\n", "\r")):
                text += ", then press Return"
        checkout = page.get("checkout") if isinstance(page, Mapping) else None
        if isinstance(page, Mapping) and isinstance(checkout, Mapping):
            text = f"{_checkout_sentence(page, checkout)} {text}."
        return text

    def bind(
        self,
        params: Optional[Mapping[str, Any]],
        *,
        user_id: str,
        browser: Optional[str] = None,
    ) -> dict[str, Any]:
        """*params* as a desktop.act approval card stores them: with the
        screen the card is made from under ``CARD_KEY`` (the app and the id
        of *user_id*'s latest outline, both empty when there is none),
        replacing anything the call itself put there. The executor asks it
        when the call is parked; the approved act then runs only on that
        screen. A ref that the outline holds adds its element's role and
        name (``target``), which say whether a weekly app approval covers a
        click on it (services.agent.app_approvals). In the owner's chosen
        *browser* ("Use my browser") it adds ``web``: the browser, the page's
        host and address, and for a step that places an order the checkout
        facts read from the page (``_checkout_facts``), for the runtime's
        policy (services.agent.my_browser). Calls no backend."""
        params = dict(params or {})
        snapshot = self._snapshot(user_id)
        screen: dict[str, Any] = {
            "app": snapshot.app if snapshot else "",
            "outline": snapshot.outline if snapshot else "",
        }
        ref = params.get("ref")
        node = snapshot.refs.get(ref) if snapshot and isinstance(ref, str) else None
        if node is not None:
            screen["target"] = {
                "role": clean_text(node.role, 40),
                "name": clean_text(_called(node), 200),
            }
        page = _web_facts(params, snapshot, node, browser)
        if page is not None:
            screen["web"] = page
        return {**params, CARD_KEY: screen}

    def precheck(
        self, params: Optional[Mapping[str, Any]], *, user_id: str
    ) -> Optional[dict[str, Any]]:
        """The refusal or error a desktop.act call would get from the checks
        that need no backend (arguments, cancel flag, blocked apps and combos,
        typing into a known password field, stale refs), or None. The runtime
        asks it before making an approval card
        (``ConnectorToolExecutor.precheck_approval``), so a call it refuses
        never gets one; ``execute`` runs the same checks again. A check that
        fails refuses the call (rule ``check_failed``). A call that brings
        its own ``CARD_KEY`` is refused like any argument no action takes:
        only ``bind`` sets it."""
        try:
            request = _parse_act(dict(params or {}))
            self._check_cancel(user_id)
            self._static_rules(request, self._snapshot(user_id))
        except _Refused as refusal:
            return {"ok": False, "refused": True, "rule": refusal.rule, "error": refusal.message}
        except _Failed as failure:
            return _error(failure.message, **failure.extra)
        except Exception as exc:  # fail closed: an unchecked act gets no card
            _log_failure("computer_precheck_failed", exc)
            return {
                "ok": False,
                "refused": True,
                "rule": "check_failed",
                "error": (
                    "Could not check this action before asking for approval, so nothing was done."
                ),
            }
        return None

    def peek_front_app(self, skip: Callable[[str], bool], max_chars: int) -> dict[str, Any]:
        """The outline of the app in front once every app *skip* names is
        passed over (``front_app_except``: the app behind Crawler's own
        Quick Ask panel), for a one-off look that is not desktop.observe: no
        refs are kept, so no user's current ones change. Blocking; never
        raises. ``{ok, app, outline: [lines]}``, or a failure shaped like
        observe's (``needs_permission``; rule ``secret_app``)."""
        try:
            with self._op_lock:
                self._preflight()
                app = self._backend.front_app_except(skip)
                if not app:
                    raise _Failed("No other app is in front.")
                secret = rules.secret_app(app)
                if secret:
                    raise _Refused(
                        "secret_app", f"{secret} holds passwords, so Crawler does not read it."
                    )
                nodes = self._read_tree(app)
        except _Refused as refusal:
            return {"ok": False, "refused": True, "rule": refusal.rule, "error": refusal.message}
        except _Failed as failure:
            return _error(failure.message, **failure.extra)
        except Exception as exc:
            _log_failure("computer_peek_failed", exc)
            return _error("Could not read the app in front.")
        out = build_outline(nodes, max_chars=max_chars)
        return {"ok": True, "app": _label(app), "outline": list(out.lines)}

    # ── dispatch ────────────────────────────────────────────────────────

    def _execute(
        self,
        family: str,
        params: Any,
        user_id: str,
        approved: bool,
        waiting: bool = False,
        browser: Optional[str] = None,
    ) -> dict[str, Any]:
        if family not in ("observe", "act"):
            return _error(f"Unknown desktop tool '{clean_text(family, 40)}'.")
        if not isinstance(user_id, str) or not user_id:
            return _error("desktop tools need a signed-in user.")
        if params is None:
            params = {}
        if not isinstance(params, Mapping):
            return _error(f"Invalid arguments for desktop.{family}.")
        params = dict(params)
        action = params.get("action")
        # Only an approved act reads a card's screen; anywhere else the
        # reserved key is an argument no action takes, and is refused.
        card = params.pop(CARD_KEY, None) if approved and family == "act" else None
        try:
            with self._op_lock:
                if family == "observe":
                    return self._observe(params, user_id, browser)
                return self._act(
                    params, user_id, approved=approved, card=card, waiting=waiting, browser=browser
                )
        except _Refused as refusal:
            logger.info(
                "computer_refused",
                tool=f"desktop.{family}",
                action=_safe_action(action),
                rule=refusal.rule,
                user_id=user_id,
            )
            return {"ok": False, "refused": True, "rule": refusal.rule, "error": refusal.message}
        except _Failed as failure:
            return _error(failure.message, **failure.extra)
        except Exception as exc:  # last resort: never raise into the agent loop
            _log_failure(
                "computer_action_failed", exc, tool=f"desktop.{family}", action=_safe_action(action)
            )
            return _error(f"desktop.{family} failed.")

    # ── per-user state ──────────────────────────────────────────────────

    def _state(self, user_id: str) -> _UserState:
        with self._state_lock:
            return self._users.setdefault(user_id, _UserState())

    def _snapshot(self, user_id: Optional[str]) -> Optional[_Snapshot]:
        if not user_id:
            return None
        with self._state_lock:
            state = self._users.get(user_id)
            return state.snapshot if state else None

    def browser_in(
        self, user_id: str, params: Any = None, *, observing: bool = False
    ) -> Optional[str]:
        """The app name of the browser a step is in, when it is one Crawler
        knows: the app an open_app or focus_window names, else the app of
        the last screen read (the app in front for a read, or with no screen
        read yet). None for any other app. The owner works in more than one
        browser ("using my chrome browser", 2026-12-17), so the executor
        asks this before it falls back to the one browser they chose."""
        if isinstance(params, Mapping) and params.get("action") in _APP_ACTIONS:
            app: Any = params.get("app")
        else:
            snapshot = None if observing else self._snapshot(user_id)
            try:
                app = snapshot.app if snapshot is not None else self._frontmost()[0]
            except _Failed:
                return None
        spec = web.by_app(app) if isinstance(app, str) and app else None
        return spec.app if spec is not None else None

    def _forget(self, user_id: str) -> None:
        with self._state_lock:
            state = self._users.get(user_id)
            if state is not None:
                state.snapshot = None

    # ── shared checks ───────────────────────────────────────────────────

    def _check_cancel(self, user_id: str) -> None:
        try:
            cancelled = bool(self._cancel_flag(user_id))
        except Exception as exc:  # no answer is not a "carry on"
            _log_failure("computer_cancel_flag_failed", exc)
            cancelled = True
        if cancelled:
            raise _Refused("cancelled", "Stopped: this task was cancelled, so nothing was done.")

    def _preflight(self) -> None:
        try:
            ok, reason = self._backend.available()
        except Exception as exc:
            _log_failure("computer_available_failed", exc)
            ok, reason = False, ""
        if not ok:
            raise _Failed(f"{_UNAVAILABLE}: {reason}" if reason else f"{_UNAVAILABLE}.")
        try:
            state = self._backend.permission()
        except Exception as exc:  # fail closed: no answer is not a grant
            _log_failure("computer_permission_failed", exc)
            state = "denied"
        if state == "denied":
            raise _Failed(_NO_PERMISSION, needs_permission=True)

    def _frontmost(self) -> tuple[str, str]:
        try:
            app, title = self._backend.frontmost()
        except BackendUnavailableError:
            raise _Failed(f"{_UNAVAILABLE}.")
        except Exception as exc:
            _log_failure("computer_frontmost_failed", exc)
            return "", ""
        return str(app or ""), str(title or "")

    def _read_tree(self, app: str) -> list[Node]:
        try:
            return list(self._backend.outline(app, MAX_NODES) or [])
        except AppNotFoundError:
            raise _Failed(f"No running app named '{_label(app)}'.")
        except BackendUnavailableError:
            raise _Failed(f"{_UNAVAILABLE}.")

    # ── observe ─────────────────────────────────────────────────────────

    def _observe(
        self, params: dict[str, Any], user_id: str, browser: Optional[str] = None
    ) -> dict[str, Any]:
        _check_keys(params, _OBSERVE_PARAMS, "desktop.observe")
        action = params.get("action")
        if action not in OBSERVE_ACTIONS:
            raise _Failed(f"action must be one of: {', '.join(OBSERVE_ACTIONS)}.")
        app = params.get("app")
        if app is not None:
            app = _app_arg(app, "app")
        max_chars = _max_chars(params.get("max_chars"))
        for_image = params.get("for_model_image", False)
        if not isinstance(for_image, bool):
            raise _Failed("for_model_image must be true or false.")
        self._check_cancel(user_id)
        self._preflight()
        if action == "apps":
            return self._apps()
        if action == "windows":
            return self._windows(app)
        result = self._outline(user_id, app=app, max_chars=max_chars, browser=browser)
        if for_image:
            self._attach_image(result)
        return result

    def _apps(self) -> dict[str, Any]:
        apps = list(self._backend.list_apps())
        front_app, title = self._frontmost()
        items: list[dict[str, Any]] = []
        for info in apps[:MAX_LIST_ITEMS]:
            item: dict[str, Any] = {
                "name": _label(info.name),
                "pid": int(info.pid),
                "active": bool(info.active),
            }
            if info.elevated:
                item["elevated"] = True
            items.append(item)
        result: dict[str, Any] = {
            "ok": True,
            "frontmost_app": _label(front_app),
            "window_title": self._title(front_app, title),
            "apps": items,
        }
        if len(apps) > MAX_LIST_ITEMS:
            result["truncated"] = True
        if any(item.get("elevated") for item in items):
            result["note"] = (
                "Apps marked elevated run as administrator; Windows does not let Crawler act in them."
            )
        return result

    def _windows(self, app: Optional[str]) -> dict[str, Any]:
        windows = list(self._backend.list_windows(app))
        if app is not None:
            windows = [w for w in windows if rules.same_app(w.app, app)]
        front_app, title = self._frontmost()
        items = [
            {"app": _label(w.app), "title": self._title(w.app, w.title), "index": int(w.index)}
            for w in windows[:MAX_LIST_ITEMS]
        ]
        result: dict[str, Any] = {
            "ok": True,
            "frontmost_app": _label(front_app),
            "window_title": self._title(front_app, title),
            "windows": items,
        }
        if len(windows) > MAX_LIST_ITEMS:
            result["truncated"] = True
        return result

    def _running_app(self, app: str) -> str:
        """The backend's own name for the running app *app* names, so the
        refs, results and approval cards carry the app's real name rather
        than the model's spelling of it."""
        if rules.secret_app(app):
            return app  # refused by the caller; nothing to look up
        for info in self._backend.list_apps():
            if rules.same_app(info.name, app):
                return str(info.name)
        raise _Failed(f"No running app named '{_label(app)}'.")

    @staticmethod
    def _title(app: str, title: str) -> str:
        # A password manager's window title can name the item on show.
        return "" if rules.secret_app(app) else clean_text(title, 120)

    def _outline(
        self,
        user_id: str,
        *,
        app: Optional[str],
        max_chars: int,
        read: Optional[tuple[str, str, list[Node]]] = None,
        browser: Optional[str] = None,
    ) -> dict[str, Any]:
        """Outline *app* (the frontmost app when None) and make its refs the
        user's current ones. The old refs are dropped first, so a failure
        here leaves the user with none rather than stale ones. *read* is a
        read of the front window made a moment ago (``_settle``), used
        instead of reading it again.

        A sheet, dialog or popover in the window is listed first, and named
        in ``modal`` with a ``note``; when the app has other windows they are
        listed in ``windows`` (title and index, for focus_window)."""
        state = self._state(user_id)
        with self._state_lock:
            last = state.snapshot
            state.snapshot = None
            ref_start = state.next_ref
        if read is not None and app is None:
            front_app, front_title, nodes = read
            target = front_app
        else:
            front_app, front_title = self._frontmost()
            if app is None:
                target = front_app
            elif rules.same_app(app, front_app):
                target = front_app
            else:
                target = self._running_app(app)
            nodes = []
        if not target:
            raise _Failed("Could not tell which app is in front; name one with app.")
        secret = rules.secret_app(target) or (rules.secret_app(app) if app else None)
        if secret:
            raise _Refused(
                "secret_app",
                f"{secret} holds passwords, so Crawler does not read its windows. {_OWNER_STEP}",
            )
        spec = web.by_app(browser) if browser and rules.same_app(target, browser) else None
        if spec is not None:
            return self._web_outline(
                state,
                spec,
                target,
                (front_app, front_title),
                nodes if read is not None and app is None else [],
                max_chars=max_chars,
                ref_start=ref_start,
                last=last,
            )
        if read is None or app is not None:
            nodes = self._read_tree(target)
        nodes, modal = _modal_first(nodes)
        if rules.same_app(target, front_app):
            title = front_title
        else:
            title = nodes[0].name if nodes and _role_of(nodes[0]) in ("window", "dialog") else ""
        # The app's menus where the platform keeps them outside the window
        # (macOS): after the window, or first while one of them is open.
        menus = self._menus(target)
        open_menu = next((m for m in menus if m.children), None)
        nodes = [*menus, *nodes] if open_menu is not None else [*nodes, *menus]
        out = build_outline(nodes, max_chars=max_chars, ref_start=ref_start)
        with self._state_lock:
            state.next_ref = out.next_ref
            state.snapshot = _Snapshot(
                app=target,
                window_title=title,
                refs=dict(out.refs),
                outline=secrets.token_hex(6),
            )
        result: dict[str, Any] = {
            "ok": True,
            "frontmost_app": _label(front_app),
            "app": _label(target),
            "window_title": clean_text(title, 120),
            "outline": list(out.lines),
            "refs": len(out.refs),
            "truncated": out.truncated,
            "secure_fields_redacted": out.secure_fields_redacted,
        }
        notes: list[str] = []
        if open_menu is not None:
            notes.append(
                f'The "{_label(open_menu.name)}" menu is open and listed first: choose one of '
                "its items, or press escape to close it."
            )
        if modal is not None:
            kind = _role_of(modal)
            named = _label(modal.name)
            result["modal"] = f'{kind} "{named}"' if named else kind
            if modal is nodes[0]:
                notes.append(
                    f"This window is a {kind}: answer it first; the window behind it "
                    "cannot be used until it closes."
                )
            else:
                notes.append(
                    f"A {kind} is open over this window and is listed first: deal with "
                    "it before the rest of the window."
                )
        windows = self._app_windows(target)
        if windows:
            result["windows"] = windows
            notes.append(
                f"{_label(target)} has {len(windows)} windows (see windows); this outline "
                "is of the focused one. focus_window(app, index) switches to another."
            )
        if notes:
            result["note"] = " ".join(notes)
        return result

    def _web_outline(
        self,
        state: _UserState,
        spec: web.Browser,
        target: str,
        front: tuple[str, str],
        nodes: list[Node],
        *,
        max_chars: int,
        ref_start: int,
        last: Optional[_Snapshot] = None,
    ) -> dict[str, Any]:
        """The outline of the page in the owner's browser (browser mode): the
        page only, small (``build_web_outline``), read once it stopped
        changing, with the active tab's address. The browser's own toolbars,
        tabs and menus are left out: open_url opens a page."""
        front_app, front_title = front
        if spec.chromium:
            self._enable_web(target)
        if not nodes or web_area(nodes) is None:
            nodes = self._stable_tree(target)
        nodes, modal = _modal_first(nodes)
        area = web_area(nodes)
        if rules.same_app(target, front_app):
            title = front_title
        else:
            title = nodes[0].name if nodes else ""
        roots = [n for n in (modal, area) if n is not None] or nodes[:1]
        out = build_web_outline(roots, max_chars=min(max_chars, WEB_MAX_CHARS), ref_start=ref_start)
        tab = web.active_tab(spec)
        url = tab[0] if tab else ""
        read_at = time.monotonic()
        if tab is None:
            url = _page_under_menu(last, spec.app, title, out.refs.values())
            if url and last is not None:
                read_at = last.at  # the moment does not start over under the menu
        # The address is the tab the browser's scripting calls active; the
        # window in front may be one it does not list. Then the site is
        # unknown, and every step keeps its card.
        if tab and url and rules.same_app(target, front_app):
            if not web.same_page(tab[1], self._frontmost()[1]):
                logger.info("my_browser_tab_mismatch", browser=spec.key)
                url = ""
        money = tuple(web.money_lines(page_texts([area] if area is not None else nodes)))
        with self._state_lock:
            state.next_ref = out.next_ref
            state.snapshot = _Snapshot(
                app=target,
                window_title=title,
                refs=dict(out.refs),
                outline=secrets.token_hex(6),
                browser=spec.app,
                url=url,
                money=money,
                at=read_at,
            )
        notes = [
            f"The page in {spec.label} (your browser). open_url opens another page in a new tab."
        ]
        if modal is not None:
            notes.append(
                f"A {_role_of(modal)} is open over the page and is listed first: deal with it first."
            )
        if out.truncated:
            notes.append("More of the page is below: scroll down, then read the fresh outline.")
        if area is None:
            notes.append(f"{spec.label} shows no web page here yet: observe again in a moment.")
        if not url:
            notes.append(
                f"Crawler could not read this tab's address: macOS asks the owner once to let "
                f"Crawler control {spec.label} (System Settings, Privacy & Security, Automation). "
                "Until then every step here waits for the owner's OK."
            )
        return {
            "ok": True,
            "frontmost_app": _label(front_app),
            "app": _label(target),
            "window_title": clean_text(title, 120),
            "browser": spec.label,
            "url": clean_text(url, 300),
            "outline": list(out.lines),
            "refs": len(out.refs),
            "truncated": out.truncated,
            "secure_fields_redacted": out.secure_fields_redacted,
            "note": " ".join(notes),
        }

    def _enable_web(self, app: str) -> None:
        """Ask a Chromium browser to show its pages to Accessibility (the
        backend does it once per process); a backend without it is left be."""
        enable = getattr(self._backend, "enable_web_access", None)
        if not callable(enable):
            return
        try:
            enable(app)
        except Exception as exc:
            _log_failure("computer_web_access_failed", exc)

    def _stable_tree(self, app: str) -> list[Node]:
        """*app*'s window, read until its page stops changing (two reads in a
        row alike, at most WEB_STABLE_READS), so refs are not handed out for
        a page that is still drawing itself."""
        previous: Optional[tuple[tuple[str, str, bool], ...]] = None
        nodes: list[Node] = []
        for reads in range(WEB_STABLE_READS):
            nodes = self._read_tree(app)
            current = _fingerprint(_page_roots(nodes))
            if current == previous:
                break
            previous = current
            if reads + 1 < WEB_STABLE_READS:
                _pause(SETTLE_POLL_S)
        return nodes

    def _menus(self, app: str) -> list[Node]:
        """*app*'s menu bar nodes from the backend (``menu_bar``: macOS keeps
        menus outside the window); [] when the backend has none to add, or
        they cannot be read (the outline goes on without them)."""
        reader = getattr(self._backend, "menu_bar", None)
        if reader is None:
            return []
        try:
            return list(reader(app) or [])
        except Exception as exc:
            _log_failure("computer_menu_bar_failed", exc)
            return []

    def _app_windows(self, app: str) -> list[dict[str, Any]]:
        """*app*'s windows (title, and index for focus_window) when it has
        more than one; [] otherwise, and when they cannot be read."""
        try:
            windows = [w for w in self._backend.list_windows(app) if rules.same_app(w.app, app)]
        except Exception as exc:
            _log_failure("computer_app_windows_failed", exc)
            return []
        if len(windows) < 2:
            return []
        return [
            {"title": self._title(w.app, w.title), "index": int(w.index)}
            for w in windows[:MAX_WINDOWS_LISTED]
        ]

    def _attach_image(self, result: dict[str, Any]) -> None:
        if self._image_source is None:
            result["image_error"] = "Screenshots are not available to this tool here."
            return
        try:
            image = self._image_source()
        except Exception as exc:
            _log_failure("computer_image_failed", exc)
            image = None
        if isinstance(image, str) and image.startswith("data:image/"):
            result["image"] = image
        else:
            result["image_error"] = "Could not take a screenshot."

    # ── act ─────────────────────────────────────────────────────────────

    def _act(
        self,
        params: dict[str, Any],
        user_id: str,
        *,
        approved: bool = False,
        card: Any = None,
        waiting: bool = False,
        browser: Optional[str] = None,
    ) -> dict[str, Any]:
        request = _parse_act(params)
        self._check_cancel(user_id)
        if request.action == "open_url":
            spec = web.by_app(browser)
            if spec is None:
                raise _Refused("my_browser_off", _MY_BROWSER_OFF)
            request = dataclasses.replace(request, app=spec.app)
        snapshot = self._snapshot(user_id)
        weekly = approved and isinstance(card, Mapping) and card.get(WEEKLY_MARK) is True
        if approved:
            self._check_card(request, snapshot, card)
        # Static rules: no backend call of any kind before these pass.
        request = self._static_rules(request, snapshot, waiting=waiting)
        self._preflight()
        if request.action in _OPENS:
            if weekly:
                self._check_front_free(request)
        else:
            assert snapshot is not None  # _static_rules refuses input without one
            if approved and not weekly:
                self._bring_forward(snapshot)
            self._live_rules(request, snapshot, waiting=waiting)
            if snapshot.browser:
                self._check_page(snapshot, card if approved else None, unasked=weekly)
        # The last word before input is sent: the user may have hit Stop
        # (or grabbed the mouse) while the screen was being checked.
        self._check_cancel(user_id)
        self._check_takeover(user_id)
        try:
            self._perform(request, user_id)
        finally:
            self._note_pointer(user_id)
        settled = self._settle(request, browser)
        did = _facts(request, snapshot.app if snapshot else None, with_role=True)
        return {"ok": True, "did": did, "then": self._then(user_id, settled, browser)}

    def _check_page(self, snapshot: _Snapshot, card: Any, *, unasked: bool) -> None:
        """Browser mode, before any input: the active tab is still on the site
        the outline showed (a page that navigated to a bank since is not the
        page the act was judged on: rule ``page_changed``), and an approved
        order step's page still shows the total its card showed (rule
        ``order_changed``). A tab whose address could not be read at outline
        time passes only for an act the owner approved on its card."""
        spec = web.by_app(snapshot.browser)
        label = spec.label if spec else _label(snapshot.app)
        if not snapshot.url:
            if unasked:
                raise _Refused(
                    "page_changed",
                    f"Could not tell which site is open in {label}, so nothing was done "
                    "without the owner's OK.",
                )
            return
        tab = web.active_tab(spec) if spec else None
        if tab is None or web.host_of(tab[0]) != web.host_of(snapshot.url):
            raise _Refused(
                "page_changed",
                f"The page in {label} changed since I last looked, so nothing was done. "
                "Call desktop.observe again.",
            )
        page = card.get("web") if isinstance(card, Mapping) else None
        checkout = page.get("checkout") if isinstance(page, Mapping) else None
        if not isinstance(checkout, Mapping) or not checkout.get("amount_usd"):
            return
        try:
            nodes = list(self._backend.outline(snapshot.app, MAX_NODES) or [])
        except Exception as exc:
            _log_failure("computer_order_check_failed", exc)
            nodes = []
        live = usd(web.order_total(web.money_lines(page_texts(_page_roots(nodes)))))
        if live is None or fmt_usd(live) != checkout.get("amount_usd"):
            raise _Refused(
                "order_changed",
                f"The order total in {label} is not the one you approved, so the order was "
                "not placed. Look at the page again first.",
            )

    def _pointer(self) -> Optional[Point]:
        try:
            point = self._backend.pointer()
        except Exception as exc:  # unreadable: no takeover can be told
            _log_failure("computer_pointer_failed", exc)
            return None
        return (int(point[0]), int(point[1])) if point is not None else None

    def _note_pointer(self, user_id: str) -> None:
        """Remember where this act left the pointer, for this turn only."""
        mark = agent_cancel.running_mark(user_id)
        point = self._pointer() if mark is not None else None
        state = self._state(user_id)
        with self._state_lock:
            state.pointer = (mark, point) if mark is not None and point is not None else None

    def _check_takeover(self, user_id: str) -> None:
        """Refuse (rule ``owner_took_over``) and stop the turn when the owner
        moved the pointer since Crawler's last act in this turn. Nothing to
        compare with (first act, approved act, unreadable pointer) is no
        takeover: this is the owner's courtesy brake, the hard rules stay
        where they are."""
        mark = agent_cancel.running_mark(user_id)
        state = self._state(user_id)
        with self._state_lock:
            left = state.pointer
        if mark is None or left is None or left[0] != mark:
            return
        now = self._pointer()
        if now is None:
            return
        (x, y), (lx, ly) = now, left[1]
        if max(abs(x - lx), abs(y - ly)) <= TAKEOVER_SLACK:
            return
        with self._state_lock:
            state.pointer = None
        agent_cancel.request_cancel(user_id)
        raise _Refused("owner_took_over", _TOOK_OVER)

    def _settle(
        self, request: _Request, browser: Optional[str] = None
    ) -> Optional[tuple[str, str, list[Node]]]:
        """Wait, reading only, for the app to finish what the act started,
        so the fresh outline shows a sheet or dialog it opened: the front
        window is read until two reads in a row match (bounded by
        SETTLE_MAX_S and SETTLE_MAX_READS). After open_app or focus_window,
        that app must also be in front with a window, and no sooner than
        SETTLE_MIN_AFTER_OPEN_S. Returns the last read, (app, title, nodes),
        for the fresh outline; None when there is none to reuse (a password
        manager is in front, whose windows are never read, or the front app
        could not be read). Never raises: the act has happened. In the
        owner's browser (browser mode) a page gets WEB_SETTLE_MAX_S, and only
        the page is compared (the browser's own spinner is not the page)."""
        opening = request.action in _OPENS
        start = time.monotonic()
        longest = WEB_SETTLE_MAX_S if browser else SETTLE_MAX_S
        deadline = start + (max(OPEN_SETTLE_MAX_S, longest) if opening else longest)
        earliest = start + (SETTLE_MIN_AFTER_OPEN_S if opening else 0.0)
        max_reads = SETTLE_MAX_READS * (2 if opening or browser else 1)
        previous: Optional[tuple[tuple[str, str, bool], ...]] = None
        try:
            for reads in range(1, max_reads + 1):
                front_app, front_title = self._frontmost()
                if not front_app or rules.secret_app(front_app):
                    return None
                nodes = list(self._backend.outline(front_app, MAX_NODES) or [])
                ready = not opening or (bool(nodes) and rules.same_app(front_app, request.app))
                page = bool(browser) and rules.same_app(front_app, str(browser))
                current = _fingerprint(_page_roots(nodes) if page else nodes) if ready else None
                now = time.monotonic()
                if (current is not None and current == previous and now >= earliest) or (
                    now >= deadline or reads == max_reads
                ):
                    return front_app, front_title, nodes
                previous = current
                _pause(SETTLE_POLL_S)
        except Exception as exc:  # the act happened; read the screen as it is
            _log_failure("computer_settle_failed", exc)
        return None

    def _check_card(self, request: _Request, snapshot: Optional[_Snapshot], card: Any) -> None:
        """An approved act runs only on the screen its card was made from
        (``bind``): input goes only to that app, and a ref only while that
        outline is the latest (after a restart ref numbers start over, so a
        ref alone could name another element). Opening or switching to an
        app does not depend on what is on screen, so it only needs the card
        to carry its screen. Reads nothing: the live rules then hold the
        front app to the outline's app, and so to the card's."""
        bound = _bound_screen(card)
        if bound is None:
            raise _Refused("unbound_approval", _UNBOUND)
        if request.action in _OPENS:
            return
        app, outline = bound
        if (
            snapshot is None
            or not rules.same_app(snapshot.app, app)
            or (request.ref is not None and snapshot.outline != outline)
        ):
            raise _Refused("screen_changed", _SCREEN_CHANGED)

    def _static_rules(
        self, request: _Request, snapshot: Optional[_Snapshot], *, waiting: bool = False
    ) -> _Request:
        """Rules decided from the request and the user's last outline alone.
        *waiting*: an approval card waits (the precheck, before the card,
        never says so)."""
        if request.action == "open_url":
            return request
        if request.action in _APP_ACTIONS:
            blocked = rules.blocked_app(request.app)
            if blocked:
                raise _Refused("blocked_app", _blocked_message(blocked))
            return request
        if snapshot is None:
            raise _Failed(
                "Look first: call desktop.observe, then act on what it shows.",
                needs_observe=True,
            )
        blocked = rules.blocked_app(snapshot.app)
        if blocked:
            raise _Refused("blocked_app", _blocked_message(blocked))
        if rules.crawler_window(snapshot.window_title):
            raise _Refused("blocked_app", _blocked_message("Crawler AI"))
        _chat_rule(snapshot.app, snapshot.window_title, waiting)
        node = None
        if request.ref is not None:
            node = snapshot.refs.get(request.ref)
            if node is None:
                raise _Failed(
                    f"{request.ref} is not in the latest outline (refs last until the next "
                    "outline). Call desktop.observe again.",
                    stale_ref=True,
                )
        if request.action == "type" and node is not None and rules.looks_secure(node):
            raise _Refused("secure_field", _SECURE_MESSAGE)
        if request.combo is not None:
            reason = keymod.blocked_reason(request.combo, snapshot.app)
            if reason:
                raise _Refused(
                    "blocked_key", f"{reason}, so Crawler never presses it. {_OWNER_STEP}"
                )
        return dataclasses.replace(request, node=node)

    def _bring_forward(self, snapshot: _Snapshot) -> None:
        """Bring the app an approved act is for back to the front when another
        app took it while the card waited: an Approve tap in Telegram, or in
        Crawler's own window, on this computer puts that app in front, and the
        act would be refused (``frontmost_changed``) only to be asked for again
        behind a focus_window card whose tap takes the front once more. The
        approval named this app, so bringing it forward is what the owner
        asked for. Never away from a blocked app other than Crawler's own
        (the login or lock window, an OS security prompt, a terminal, a
        password manager: the owner may be typing a password there), and not
        when the front app cannot be read. Sends no input: the live rules
        that follow read the front app again and still refuse when it did not
        come forward."""
        front_app, front_title = self._frontmost()
        blocked = rules.blocked_app(front_app) if front_app else None
        if not front_app or (blocked is not None and blocked != rules.CRAWLER_APP):
            return
        if rules.same_app(front_app, snapshot.app):
            # The same app, another of its windows: an Approve tap in Telegram's
            # web page, in the browser Crawler is working in.
            index = self._window_behind(snapshot, front_title)
            if index is not None:
                try:
                    self._backend.focus_window(snapshot.app, index)
                except Exception as exc:  # the front check below refuses the act
                    _log_failure("computer_bring_forward_failed", exc)
                    return
                deadline = time.monotonic() + BRING_FORWARD_WAIT_S
                while time.monotonic() < deadline:
                    if self._frontmost()[1] == snapshot.window_title:
                        return
                    time.sleep(_BRING_FORWARD_POLL_S)
            return
        for _ in range(BRING_FORWARD_ATTEMPTS):
            try:
                self._backend.focus_window(snapshot.app, 0)
            except Exception as exc:  # the front check below refuses the act
                _log_failure("computer_bring_forward_failed", exc)
                return
            # Activation can land a moment after the call returns (macOS).
            deadline = time.monotonic() + BRING_FORWARD_WAIT_S
            while time.monotonic() < deadline:
                if rules.same_app(self._frontmost()[0], snapshot.app):
                    return
                time.sleep(_BRING_FORWARD_POLL_S)

    def _window_behind(self, snapshot: _Snapshot, front_title: str) -> Optional[int]:
        """Where the outline's window is among its app's windows when another
        of them is in front now (found by title); None when it is in front,
        or no window carries its title any more (a page renamed itself)."""
        if not snapshot.window_title or front_title == snapshot.window_title:
            return None
        try:
            windows = self._backend.list_windows(snapshot.app)
        except Exception as exc:
            _log_failure("computer_windows_failed", exc)
            return None
        return next(
            (w.index for w in windows if w.index and w.title == snapshot.window_title), None
        )

    def _check_front_free(self, request: _Request) -> None:
        """An open_app or focus_window a weekly app approval runs takes the
        front from whatever the owner is using, with no tap just before it.
        Refused (rule ``owner_busy``) when that may be a password: a blocked
        app other than Crawler's own (the login window, a terminal, a
        password manager), a focused password field, or a front app or
        focused element that cannot be read. Crawler's own window is the
        exception to the last: the owner asks from there, and macOS often
        cannot read its chat box, so only a field that reads as a password
        refuses. So is one of the owner's browsers, whose focus macOS often
        cannot read on a web page (on 2026-12-18 that refused "book it in my
        Chrome" from Arc): its window is read instead, and a password field
        anywhere in it, or a window that cannot be read, refuses. Nothing is
        refused when the app is in front already. Sends no input."""
        front_app, _ = self._frontmost()
        if front_app and rules.same_app(front_app, request.app):
            return
        blocked = rules.blocked_app(front_app) if front_app else None
        own = blocked == rules.CRAWLER_APP
        busy = not front_app or (blocked is not None and not own)
        why = "app" if busy else ""
        if not busy:
            try:
                focused = self._backend.focused()
            except Exception as exc:
                _log_failure("computer_focused_failed", exc)
                focused = None
            busy = rules.looks_secure(focused) if focused is not None else not own
            why = "password_field" if focused is not None else "focus_unknown"
            if busy and focused is None and web.by_app(front_app) is not None:
                busy = self._shows_password(front_app)
        if busy:
            logger.info("computer_owner_busy", front=front_app or "", why=why)
            what = _label(front_app) if front_app else "The app in front"
            raise _Refused(
                "owner_busy",
                f"{what} is in front and may be taking a password, so Crawler did not switch "
                f"to {_label(request.app)} on its own. Ask the owner to switch, or try again "
                "once they are done there.",
            )

    def _shows_password(self, app: str) -> bool:
        """Whether *app*'s front window shows a password field; True when
        the window cannot be read."""
        try:
            todo = list(self._backend.outline(app, MAX_NODES))
        except Exception as exc:
            _log_failure("computer_outline_failed", exc)
            return True
        if not todo:
            return True
        while todo:
            node = todo.pop()
            if rules.looks_secure(node):
                return True
            todo.extend(node.children or ())
        return False

    def _live_rules(self, request: _Request, snapshot: _Snapshot, *, waiting: bool = False) -> None:
        """Rules that need the screen as it is now. They read (frontmost app,
        focused element, the target window) and send no input. The front app
        is checked first and again last: the window scan in between can take
        seconds, and input goes to whatever is in front when it is sent."""
        self._check_front(snapshot, waiting)
        self._check_window(request, snapshot)
        self._check_front(snapshot, waiting)

    def _check_front(self, snapshot: _Snapshot, waiting: bool = False) -> None:
        front_app, front_title = self._frontmost()
        if not front_app:
            raise _Refused(
                "unknown_app", "Could not tell which app is in front, so nothing was done."
            )
        blocked = rules.blocked_app(front_app)
        if blocked:
            raise _Refused("blocked_app", _blocked_message(blocked))
        # Crawler's own web UI in a browser: acting there could approve its
        # own approval cards.
        if rules.crawler_window(front_title):
            raise _Refused("blocked_app", _blocked_message("Crawler AI"))
        if not rules.same_app(front_app, snapshot.app):
            raise _Refused(
                "frontmost_changed",
                f"{_label(front_app)} is in front now, not {_label(snapshot.app)} (the app the "
                f"latest outline showed), so nothing was done. Call desktop.observe again, or "
                f"focus_window to bring {_label(snapshot.app)} back.",
            )
        # The app is the outline's (checked above); its window may have
        # turned into Telegram Web or Slack since.
        _chat_rule(front_app, front_title, waiting)
        # Another window of the app took the front (the owner clicked it, or
        # tapped Approve in a chat page there): a click by the old outline
        # would land in that window instead.
        if self._window_behind(snapshot, front_title) is not None:
            raise _Refused(
                "frontmost_changed",
                f"Another {_label(snapshot.app)} window is in front now "
                f"({front_title or 'untitled'!r}), not {snapshot.window_title!r} (the window the "
                "latest outline showed), so nothing was done. Use focus_window to bring that "
                "window back, then act on the outline it returns.",
            )

    def _check_window(self, request: _Request, snapshot: _Snapshot) -> None:
        typing = (request.action == "type" and request.node is None) or (
            request.combo is not None and keymod.enters_text(request.combo)
        )
        if typing:
            try:
                focused = self._backend.focused()
            except Exception as exc:
                _log_failure("computer_focused_failed", exc)
                focused = None
            if focused is None:
                raise _Refused(
                    "focus_unknown",
                    "Could not tell which field has keyboard focus, so nothing was typed. "
                    "Call desktop.observe and pass the field's ref.",
                )
            if rules.looks_secure(focused):
                raise _Refused("secure_field", _SECURE_MESSAGE)
        try:
            nodes = list(self._backend.outline(snapshot.app, MAX_NODES) or [])
        except Exception as exc:  # cannot check for payment fields: do nothing
            _log_failure("computer_check_failed", exc)
            raise _Refused(
                "check_failed",
                "Could not read the window to check it before acting, so nothing was done.",
            )
        scan = build_outline(
            nodes,
            max_chars=_CHECK_MAX_CHARS,
            max_lines=_CHECK_MAX_LINES,
            max_depth=_CHECK_MAX_DEPTH,
            include_hidden=True,
        )
        reason = rules.payment_reason(scan.lines)
        if reason:
            raise _Refused(
                "payment",
                f"The {_label(snapshot.app)} window shows {reason}. Crawler never enters or "
                f"submits payment details. {_OWNER_STEP}",
            )
        if request.action == "type" and request.node is not None:
            live = _find_handle(nodes, request.node.handle)
            if live is not None and rules.looks_secure(live):
                raise _Refused("secure_field", _SECURE_MESSAGE)
        if request.point is not None:
            window = nodes[0] if nodes else None
            if window is None or not window.contains(request.point):
                x, y = request.point
                raise _Refused(
                    "outside_window",
                    f"({x}, {y}) is outside the {_label(snapshot.app)} window, so nothing was "
                    "clicked. Use a ref from desktop.observe, or a point inside the window.",
                )

    def _perform(self, request: _Request, user_id: str) -> None:
        backend = self._backend
        action = request.action
        try:
            if action in ("click", "double_click"):
                target = request.node if request.node is not None else request.point
                assert target is not None
                backend.click(target, double=action == "double_click")
            elif action == "type":
                backend.type_text(request.text, request.node)
            elif action == "key":
                assert request.combo is not None
                backend.key(request.combo)
            elif action == "scroll":
                backend.scroll(request.direction, SCROLL_AMOUNT)
            elif action == "open_app":
                backend.open_app(request.app)
            elif action == "open_url":
                spec = web.by_app(request.app)
                assert spec is not None  # _act refuses open_url without the owner's browser
                web.open_url(spec, request.url)
            else:
                backend.focus_window(request.app, request.index)
        # The backend's own hard-rule checks (defence in depth): it saw what
        # the toolkit could not (a localized or executable name that is a
        # blocked app, focus landing on a password field mid-typing, another
        # app's window over the click point). Refusals, in the toolkit's words.
        except BlockedTargetError as exc:
            self._forget(user_id)
            raise _Refused("blocked_app", _blocked_message(_label(exc.app) or "that app"))
        except FocusUnknownError:
            # 2026-12-18: another app's dialog held the keyboard for six
            # minutes; each approved text to a friend was refused as "a
            # password field", looked at again and asked for again, five cards.
            self._forget(user_id)
            raise _Refused("focus_unknown", _KEYBOARD_ELSEWHERE)
        except SecureTargetError:
            self._forget(user_id)
            raise _Refused(
                "secure_field",
                "The field with keyboard focus is a password field (or Crawler could not tell "
                "which field has focus), so Crawler stopped typing: it never types into "
                f"password fields. {_OWNER_STEP} Call desktop.observe to see what was entered.",
            )
        except FocusElsewhereError:
            self._forget(user_id)
            raise _Failed(
                "Nothing was typed: the cursor stayed in another text field, even after a "
                "click on the one you named. Call desktop.observe; if that other field still "
                "holds something unfinished (a name being entered), finish it there first "
                "(Enter or Tab), then type again."
            )
        except CoveredTargetError:
            self._forget(user_id)
            raise _Refused(
                "covered",
                "Another app's window covers that spot (or Crawler could not tell whose "
                "window it is), so nothing was clicked. Call desktop.observe again.",
            )
        except ElementGoneError:
            self._forget(user_id)
            raise _Failed(
                "That element is no longer on screen. Call desktop.observe again.", stale_ref=True
            )
        except AppNotFoundError:
            self._forget(user_id)
            if action not in _APP_ACTIONS:
                raise _Failed(
                    "That app is no longer running. Call desktop.observe again.", stale_ref=True
                )
            what = f"window {request.index} of " if action == "focus_window" else ""
            raise _Failed(f"Could not find {what}an app named '{_label(request.app)}'.")
        except ElevatedTargetError:
            self._forget(user_id)
            raise _Failed(
                "That window runs as administrator, and Windows does not let Crawler control it. "
                + _OWNER_STEP
            )
        except BackendUnavailableError:
            raise _Failed(f"{_UNAVAILABLE}.")
        except Exception as exc:
            self._forget(user_id)
            _log_failure("computer_act_failed", exc, action=action)
            raise _Failed(
                f"desktop.act {action} failed; it may or may not have taken effect. "
                "Call desktop.observe to check."
            )

    def _then(
        self,
        user_id: str,
        settled: Optional[tuple[str, str, list[Node]]] = None,
        browser: Optional[str] = None,
    ) -> dict[str, Any]:
        """The fresh outline an act returns, from the settled read when
        there is one (``_settle``). The act already happened, so a failure
        here is reported inside ``then`` and never as the act's."""
        try:
            return self._outline(
                user_id, app=None, max_chars=DEFAULT_MAX_CHARS, read=settled, browser=browser
            )
        except _Refused as refusal:
            return {"ok": False, "withheld": True, "error": refusal.message}
        except _Failed as failure:
            return _error(failure.message)
        except Exception as exc:
            self._forget(user_id)
            _log_failure("computer_then_failed", exc)
            return _error("Could not read the screen after the action; call desktop.observe.")
