"""Declares the "text_autopilot" capability ("Text autopilot"): new iMessages
from people the owner listed start a run that may book a free restaurant table
and text them back (services/imessage), with its budgets and its Full Disk
Access state.

Why it exists: reading Messages and texting on the owner's behalf is as
personal as Crawler gets, so it is off by default, high risk, macOS only, and
needs the trigger switches and Crawler's browser. ``imessage.reply`` is its one
tool. The probe never opens chat.db itself: it reports what the poller last
saw (services.imessage.poller.ACCESS), so a missing Full Disk Access grant
shows as "needs setup" with the fix instead of failing every few seconds.
The settings are the autopilot runs' own budget (cents a run and a day, runs a
day), apart from scheduled tasks'.
"""

from __future__ import annotations

from services.capabilities.base import Availability, Capability, ProbeResult, ReportContext

KEY = "text_autopilot"
FULL_DISK_ACCESS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"

AUTOPILOT_SETTINGS_DEFAULTS = {
    "run_cap_cents": 100,
    "day_cap_cents": 300,
    "runs_per_day": 12,
}


def availability(ctx: ReportContext) -> Availability:
    if ctx.in_container or ctx.platform != "darwin":
        return Availability(
            False, "Text autopilot reads Messages, so it works only when Crawler runs on a Mac."
        )
    return Availability(True)


def probe(ctx: ReportContext) -> ProbeResult:
    from services.imessage.poller import ACCESS

    state, detail = ACCESS.get("state", "unknown"), ACCESS.get("detail", "")
    if state == "granted":
        return ProbeResult("granted", "Crawler can read new messages.")
    if state == "denied":
        return ProbeResult(
            "denied",
            detail or "macOS has not given Crawler Full Disk Access, which reading Messages needs.",
            fix_url=FULL_DISK_ACCESS_URL,
            fix_steps=(
                "Open System Settings › Privacy & Security › Full Disk Access.",
                "Turn on Crawler AI (add it with + if it is not listed), then quit and reopen Crawler.",
                "The first text back asks to let Crawler control Messages: allow it "
                "(System Settings › Privacy & Security › Automation › Crawler AI › Messages).",
            ),
        )
    return ProbeResult("unknown", "Checked when an iMessage trigger is active.")


CAPABILITY = Capability(
    key=KEY,
    label="Text autopilot",
    description=(
        "When someone you listed on an iMessage trigger texts you, Crawler reads the chat and "
        "does your task for it, like booking a restaurant table, then texts them back. It only "
        "books without asking where you turned that on, and never pays. With 'Ask me about "
        "every text' on Automations, any one-on-one text gets read, and Crawler gets what they "
        "asked for ready (like your resume from Documents) and asks you before sending anything. "
        "You can also ask Crawler to text someone: one request shows who and what before it goes."
    ),
    tools=("imessage.reply", "imessage.send", "documents.find"),
    default_enabled=False,
    risk="high",
    when_denied=(
        "Text autopilot is off. The owner can turn on 'Text autopilot' in Settings, under Permissions."
    ),
    availability=availability,
    probe=probe,
    requires=("event_triggers", "trigger_runs", "browser_act"),
)
