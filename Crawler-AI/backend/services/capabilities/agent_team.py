"""Declares the "agent_team" capability: let a master model split a bigger
request into sub-tasks for cheaper worker models, have a checker verify each
part, and answer only when both approve.

Why it exists: one model doing a five-part request in one pass drops parts
and costs strong-model rates for easy steps. The switch and its budgets
belong under Settings → Permissions with the other spending caps. A policy
switch, not a toolkit: it claims no tools; the runtime reads it each turn
(AgentRuntime.use_team_settings).
"""

from __future__ import annotations

from services.capabilities.base import Capability

KEY = "agent_team"

# Budgets in cents for one team task; model overrides "" mean automatic.
TEAM_SETTINGS_DEFAULTS = {
    "live_limit_cents": 100,
    "background_limit_cents": 15,
    "cheap_model": "",
    "standard_model": "",
    "strong_model": "",
}

CAPABILITY = Capability(
    key=KEY,
    label="Split bigger requests across a checked team",
    description=(
        "For a request with several parts, a lead model plans the parts, cheaper models do "
        "them, and a checker verifies each one before you get an answer. Changes still need "
        "your OK as usual."
    ),
    tools=(),
    default_enabled=True,
    risk="low",
    when_denied="Every request is answered by one model, since the checked team is turned off.",
)
