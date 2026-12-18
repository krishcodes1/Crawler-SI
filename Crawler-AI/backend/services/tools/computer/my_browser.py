"""The owner's own web browser on this Mac ("Use my browser"): which browsers
Crawler knows, which one to use, the address of its active tab, opening a
page in a new tab, and the prices and order total a page shows.

Why it exists: with "Use my browser" on, desktop.observe and desktop.act work
in the owner's real Chrome, Arc, Brave, Edge or Safari window, already signed
in, the way a person would (Accessibility plus the real mouse and keyboard).
Nothing is copied out of the browser: no cookies, no saved passwords, no
profile files are read. What Crawler learns of a page is what Accessibility
shows on screen, plus the active tab's address and title, asked through the
browser's own AppleScript (macOS asks the owner once to allow it).

Every outside program is run with an argument list (never a shell) through
``run``, which the tests replace: no test ever asks a real browser anything
(tests/conftest.py).

Connects to: services/tools/computer/toolkit.py (browser mode),
services/agent/my_browser.py (the policy and the executor's side),
services/capabilities/my_browser.py (the switch and its picker),
api/routes/capabilities.py (the installed browsers for the picker).
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Optional, Sequence
from urllib.parse import urlsplit

import structlog

from services.tools.browser.checkout.amounts import Money, parse_money, usd
from services.tools.browser.checkout.markers import MONEY_RE, TOTAL_LABEL_RE
from services.tools.computer import rules

logger = structlog.get_logger(__name__)

OSASCRIPT = "/usr/bin/osascript"
OPEN = "/usr/bin/open"
# How long one AppleScript question may take (a busy browser answers late;
# no answer means "address unknown", and every step then keeps its card).
SCRIPT_TIMEOUT_S = 4.0
MAX_URL_CHARS = 2000
# The setting's value that means "the Mac's default browser".
DEFAULT = "default"


def _chromium_script(app: str) -> str:
    return (
        f'tell application "{app}"\n'
        '  if (count of windows) is 0 then return ""\n'
        # Asked of the tab in place, never through a variable: Arc cannot turn a tab it
        # handed back into a reference again (error -1700), so every step looked unknown.
        "  return (URL of active tab of front window) & linefeed"
        " & (title of active tab of front window)\n"
        "end tell"
    )


_SAFARI_SCRIPT = (
    'tell application "Safari"\n'
    '  if (count of documents) is 0 then return ""\n'
    "  return (URL of front document) & linefeed & (name of front document)\n"
    "end tell"
)


# Arc opens a link another app hands it in a "Little Arc" window, which its
# scripting does not list: the address Crawler then read was the main window's
# (another site), so the page is opened as an ordinary tab instead. The
# address is passed as an argument, never written into the script.
_ARC_OPEN_SCRIPT = (
    "on run argv\n"
    '  tell application "Arc"\n'
    "    activate\n"
    '    if (count of windows) is 0 then error "no window"\n'
    "    tell front window to make new tab with properties {URL:(item 1 of argv)}\n"
    "  end tell\n"
    "end run"
)


@dataclass(frozen=True)
class Browser:
    key: str  # what the capability's setting stores
    app: str  # the app bundle's name, as the desktop backend names apps
    label: str
    # Chromium browsers show web pages to Accessibility only when asked
    # (AXManualAccessibility); Safari always does.
    chromium: bool
    # A fixed AppleScript that answers "<address>\n<title>" of the active tab.
    script: str
    # A fixed AppleScript that opens its one argument in a new tab, for a
    # browser where ``open -a`` does not ("" = ``open -a`` does).
    open_script: str = ""


BROWSERS: tuple[Browser, ...] = (
    Browser("chrome", "Google Chrome", "Chrome", True, _chromium_script("Google Chrome")),
    Browser("arc", "Arc", "Arc", True, _chromium_script("Arc"), _ARC_OPEN_SCRIPT),
    Browser("brave", "Brave Browser", "Brave", True, _chromium_script("Brave Browser")),
    Browser("edge", "Microsoft Edge", "Edge", True, _chromium_script("Microsoft Edge")),
    Browser("safari", "Safari", "Safari", False, _SAFARI_SCRIPT),
)
KEYS: tuple[str, ...] = tuple(b.key for b in BROWSERS)
APP_DIRS: tuple[str, ...] = ("/Applications", os.path.expanduser("~/Applications"))


def _run(argv: Sequence[str]) -> str:
    """Run one outside program by its argument list and answer its output;
    raises on a failure or a timeout."""
    done = subprocess.run(
        list(argv), capture_output=True, text=True, timeout=SCRIPT_TIMEOUT_S, check=False
    )
    if done.returncode != 0:
        raise RuntimeError((done.stderr or "").strip()[:200] or f"exit {done.returncode}")
    return done.stdout


# Replaced in tests (tests/conftest.py): no test runs a real program.
run = _run


def _default_app() -> str:
    """The bundle name of the app macOS opens web links with ("Arc"), or ""."""
    try:
        from AppKit import NSURL, NSWorkspace  # pyobjc, as the Mac backend uses

        url = NSWorkspace.sharedWorkspace().URLForApplicationToOpenURL_(
            NSURL.URLWithString_("https://example.com")
        )
        path = str(url.path()) if url is not None else ""
    except Exception as exc:  # no AppKit (not a Mac), or no answer
        logger.info("my_browser_default_unknown", error_type=type(exc).__name__)
        return ""
    base = os.path.basename(path.rstrip("/"))
    return base[:-4] if base.lower().endswith(".app") else base


# Replaced in tests, like ``run``.
default_app = _default_app


def by_key(key: object) -> Optional[Browser]:
    return next((b for b in BROWSERS if b.key == key), None)


def by_app(name: object) -> Optional[Browser]:
    """The browser an app name is (its bundle name, any case), or None."""
    if not isinstance(name, str) or not name.strip():
        return None
    return next((b for b in BROWSERS if rules.same_app(b.app, name)), None)


def installed(exists: object = os.path.isdir) -> list[Browser]:
    """The known browsers installed in /Applications or ~/Applications."""
    check = exists if callable(exists) else os.path.isdir
    return [b for b in BROWSERS if any(check(os.path.join(d, f"{b.app}.app")) for d in APP_DIRS)]


def default_browser() -> Optional[Browser]:
    """The Mac's default browser, when it is one Crawler knows."""
    return by_app(default_app())


def resolve(key: object) -> Optional[Browser]:
    """The browser the owner picked (*key*), or the Mac's default browser
    for ``"default"``, an empty or an unknown value."""
    return by_key(key) or default_browser()


def active_tab(browser: Browser) -> Optional[tuple[str, str]]:
    """(address, title) of *browser*'s active tab, or None when there is no
    window or it cannot be told (macOS asks the owner once to let Crawler
    control the browser: until then there is no answer)."""
    try:
        out = run([OSASCRIPT, "-e", browser.script])
    except Exception as exc:
        # macOS's error number only ("-1743": Crawler may not control this
        # browser, Privacy & Security > Automation), never the message.
        code = re.search(r"\((-\d{3,5})\)\s*$", str(exc))
        logger.info(
            "my_browser_tab_unknown",
            browser=browser.key,
            error_type=type(exc).__name__,
            code=code.group(1) if code else None,
        )
        return None
    url, _, title = (out or "").strip("\n").partition("\n")
    url = url.strip()
    return (url[:MAX_URL_CHARS], title.strip()[:300]) if url else None


def check_url(url: object) -> str:
    """*url* when it is an http(s) address with a host and no sign-in in it,
    else ValueError with a sentence for the model."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("open_url needs url, an http or https address.")
    url = url.strip()
    if len(url) > MAX_URL_CHARS or any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        raise ValueError("url must be one http or https address with no spaces.")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("url must start with https:// (or http://) and name a site.")
    if "@" in parts.netloc:
        raise ValueError("url may not carry a user name or password.")
    return url


def host_of(url: object) -> str:
    """The host of an http(s) address, lower case, or ""."""
    if not isinstance(url, str):
        return ""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname or ""
    except ValueError:
        return ""
    return host.lower() if parts.scheme in ("http", "https") else ""


def open_url(browser: Browser, url: str) -> None:
    """Open *url* in a new tab of *browser* (it comes to the front). The
    owner's other tabs are never touched."""
    url = check_url(url)
    if browser.open_script:
        try:
            run([OSASCRIPT, "-e", browser.open_script, url])
            return
        except Exception as exc:  # no window yet, or not allowed: the plain way
            logger.info("my_browser_open_plain", browser=browser.key, error_type=type(exc).__name__)
    run([OPEN, "-a", browser.app, url])


def same_page(tab_title: str, window_title: str) -> bool:
    """False when the active tab the browser's scripting names is plainly not
    the window in front (a Little Arc window, a pop-up: windows scripting does
    not list), so its address is not that window's. A browser may add its own
    name to a window's title, so one title inside the other is the same page;
    an empty title proves nothing."""
    tab, window = tab_title.strip().casefold(), window_title.strip().casefold()
    return not tab or not window or tab in window or window in tab


# ── What a page shows about money ──────────────────────────────────────────

MAX_MONEY_LINES = 60
MONEY_LINE_CHARS = 120
MAX_ITEMS = 6
# Lines that are a part of the total, never an item.
_NOT_ITEM = re.compile(
    TOTAL_LABEL_RE.pattern
    + r"|sub-?\s?total|shipping|delivery|tax|vat|discount|savings|coupon|promo|handling|fee"
    r"|estimated|before",
    re.IGNORECASE,
)


def money_lines(texts: Iterable[str]) -> list[str]:
    """The page's own lines that carry a price or a total label, in page
    order (at most MAX_MONEY_LINES, each cut to MONEY_LINE_CHARS)."""
    out: list[str] = []
    for text in texts:
        if len(out) >= MAX_MONEY_LINES:
            break
        line = " ".join(str(text or "").split())[:MONEY_LINE_CHARS]
        if line and (MONEY_RE.search(line) or TOTAL_LABEL_RE.search(line)):
            out.append(line)
    return out


def order_total(lines: Sequence[str]) -> Optional[Money]:
    """The order total the page shows: the last line labelled as a total
    ("Order total: $23.45"), with its amount on that line or the next one.
    None when the page shows none."""
    found: Optional[Money] = None
    for index, line in enumerate(lines):
        if not TOTAL_LABEL_RE.search(line):
            continue
        money = parse_money(line)
        if money is None and index + 1 < len(lines):
            money = parse_money(lines[index + 1])
        if money is not None:
            found = money
    return found


_WORD = re.compile(r"[^\W\d_]{2,}")


def order_items(lines: Sequence[str]) -> list[str]:
    """Up to MAX_ITEMS priced lines that name something (not a bare amount)
    and are not a part of the total."""
    return [
        line
        for line in lines
        if MONEY_RE.search(line) and _WORD.search(line) and not _NOT_ITEM.search(line)
    ][:MAX_ITEMS]


def total_usd(lines: Sequence[str]) -> Optional[Decimal]:
    """The order total in US dollars, or None (no total, or not dollars)."""
    return usd(order_total(lines))
