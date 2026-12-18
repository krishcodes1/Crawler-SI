"""Declares the "model_failover" capability: when a chat turn's model call
fails because the provider is in trouble (an outage, a rate limit, a refused
key or model), finish the turn on a backup provider and model the owner
named, and rest the failing pair for a while.

Why it exists: one provider having a bad minute should not end every chat
with an error when the owner holds a key for another. A policy switch, not a
toolkit: it claims no tools; the runtime reads its settings each turn
(AgentRuntime.use_failover_settings, services/agent/failover.py). Both
settings blank (the default) means no failover. A turn on a local Ollama
model never fails over to a cloud provider or an Ollama cloud model.
Scheduled, trigger and errand runs never fail over: their runner retries
on the chat model instead (services/automation/turns.py).
"""

from __future__ import annotations

from services.capabilities.base import Capability

KEY = "model_failover"

# The backup pair; "" (both) means no failover.
FAILOVER_SETTINGS_DEFAULTS = {"fallback_provider": "", "fallback_model": ""}

CAPABILITY = Capability(
    key=KEY,
    label="Switch to a backup AI when yours fails",
    description=(
        "If your AI service is down, busy or refuses your key partway through a chat reply, "
        "Crawler finishes it on the backup service and model you name below. Nothing runs "
        "twice. A local Ollama model never switches to an online service."
    ),
    tools=(),
    default_enabled=True,
    risk="low",
    when_denied="A reply ends with an error when your AI service fails, since the backup is turned off.",
)
