"""Declares the "event_triggers" capability that gates the triggers.* tools and
the trigger sweeper: "Tell me when something happens in my apps".

Why it exists: a trigger reads a connected app on a schedule and messages the
owner for as long as it exists, so the owner gets one switch for it, off by
default. The sweeper re-reads the same switch before every check and every
message (a gate that cannot answer counts as off). It needs no chat channel:
what a trigger finds shows in the app and on the on-screen buddy, and goes to
Telegram or Slack too when one is linked. Running a task when a trigger fires
is a second switch, "trigger_runs".
"""

from __future__ import annotations

from services.capabilities.base import Capability

CAPABILITY = Capability(
    key="event_triggers",
    label="Tell me when something happens in my apps",
    description=(
        "Check your connected apps on a schedule (new mail from people you name, Canvas "
        "posts and grades, meetings about to start, new files in a folder) and tell you in "
        "Crawler, and on Telegram or Slack if you linked one."
    ),
    tools=("triggers.",),
    default_enabled=False,
    risk="medium",
    when_denied=(
        "Alerts from your apps are turned off. You can turn on 'Tell me when something "
        "happens in my apps' in Settings → Permissions."
    ),
)
