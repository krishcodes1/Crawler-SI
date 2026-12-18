"""Declares the "shortcuts" capability behind shortcuts.list and shortcuts.run.

Why it exists: Running the owner's Apple Shortcuts acts in their Mac apps, so
it is its own switch, off by default, and only offered on macOS outside a
container, where /usr/bin/shortcuts exists.

Run my Shortcuts: shortcuts.list (READ) and shortcuts.run (EXECUTE, an
approval card every time). No probe: macOS asks for no permission to run
shortcuts; a shortcut that touches an app may ask on its own the first time.
"""

from __future__ import annotations

from services.capabilities.base import Availability, Capability, ReportContext


def availability(ctx: ReportContext) -> Availability:
    if ctx.in_container:
        return Availability(
            False,
            "Not available in this environment (container). It works when Crawler runs directly on your Mac.",
        )
    if ctx.platform != "darwin":
        return Availability(False, "Apple Shortcuts is on macOS only.")
    return Availability(True)


CAPABILITY = Capability(
    key="shortcuts",
    label="Run my Shortcuts",
    description=(
        "See the names of your Apple Shortcuts and run one you approve, so Crawler can act in "
        "Mail, Calendar, Notes, Messages, Reminders, Music and Files. Every run asks you first."
    ),
    tools=("shortcuts.",),
    default_enabled=False,
    risk="high",
    when_denied="Running your Shortcuts is turned off. You can turn it on in Settings → Permissions.",
    availability=availability,
)
