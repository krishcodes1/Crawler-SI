"""Declares the "daily_spend_cap" capability: a limit on what each person's
chats and background runs may spend on the AI service in one day.

Why it exists: one long errand or a runaway loop should not run up the
owner's AI bill unseen; past the limit a person's turns stop until midnight
in their time zone (backlog B2). A policy switch, not a toolkit: it claims
no tools; the runtime reads it at the start of each turn
(AgentRuntime.use_daily_budget, services/usage/budget.py).
"""

from __future__ import annotations

from services.capabilities.base import Capability

KEY = "daily_spend_cap"

# Whole cents per person per day, like the other cents settings ($5).
DAILY_SPEND_SETTINGS_DEFAULTS = {"daily_limit_cents": 500}

CAPABILITY = Capability(
    key=KEY,
    label="Limit what each person spends on AI per day",
    description=(
        "Once a person's AI use today reaches the limit below, Crawler stops answering them "
        "until midnight their time. It warns them at 80%. /budget shows where they are."
    ),
    tools=(),
    default_enabled=True,
    risk="low",
    when_denied="There is no daily AI spending limit, since it is turned off.",
)
