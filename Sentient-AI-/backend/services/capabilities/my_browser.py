"""Declares the "my_browser" capability ("Use my browser"): Crawler does web
tasks in the owner's own browser window on this Mac (Chrome, Arc, Brave, Edge
or Safari), already signed in, instead of in its own separate browser.

Why it exists: the owner's words: "the whole point of crawler is to do stuff
like this without too much user input". In its own browser Crawler is signed
in to nothing and reads whole pages; in the owner's window it is signed in
where the owner is and reads only what is on screen, through the computer
control tools (desktop.observe and desktop.act, Accessibility plus the real
mouse and keyboard). Nothing is copied from the browser: no cookies, no
saved passwords, no profile files.

A policy switch, not a toolkit: it claims no tools (tools=()), needs "Control
this computer" (computer_control) on, and is read per desktop.act call. With
it on, and only in a turn the owner started (chat, Quick Ask, their own
Telegram or Slack), an act in the chosen browser runs without a card except
on a sensitive site, at a checkout, a send on a mail, chat or social site,
or a download or upload (services/agent/my_browser.py). Unattended runs
never use it. Its one setting is which browser ("default": the Mac's).

Connects to: services/agent/my_browser.py (policy, owner check, checkout
card and spending limit), services/tools/computer/toolkit.py (browser mode),
api/routes/capabilities.py (the installed browsers for the picker).
"""

from __future__ import annotations

from services.capabilities.base import Availability, Capability, ReportContext
from services.tools.computer.my_browser import DEFAULT

KEY = "my_browser"
# "default" is the Mac's default browser; otherwise a key of
# services.tools.computer.my_browser.BROWSERS ("chrome", "arc", ...).
MY_BROWSER_SETTINGS_DEFAULTS: dict[str, str] = {"browser": DEFAULT}


def availability(ctx: ReportContext) -> Availability:
    if ctx.in_container:
        return Availability(
            False,
            "Not available in this environment (container). It works when Crawler runs directly on your Mac.",
        )
    if ctx.platform != "darwin":
        return Availability(False, "Using your own browser works on macOS only for now.")
    return Availability(True)


CAPABILITY = Capability(
    key=KEY,
    label="Use my browser",
    description=(
        "Crawler does web tasks in your own browser, signed in as you, while you watch or "
        "from Telegram. Move the mouse to stop it. It still asks before paying, on banking "
        "and other sensitive sites, before sending as you, and before downloads; it never "
        "types passwords or card numbers."
    ),
    tools=(),
    default_enabled=False,
    risk="high",
    when_denied=(
        "Web tasks run in Crawler's own browser, which is not signed in to the person's "
        "accounts. The owner can turn on 'Use my browser' in Settings, under Permissions."
    ),
    availability=availability,
    requires=("computer_control",),
)
