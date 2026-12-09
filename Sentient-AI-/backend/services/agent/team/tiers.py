"""Which model each team tier uses: "cheap" is the provider's small model
(or the owner's override), "standard" and "strong" are the chat's own model
unless overridden. Always the chat's provider, so no new key is needed and
a local Ollama install stays local.

Why it exists: the point of a team is to do easy parts on a cheap model.
A cheap default the provider refuses is remembered for the rest of the task
(mark_failed), so a missing model costs one failed call, not the task.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

# Checked against services/usage/pricing.py: every one is priced there.
CHEAP_DEFAULTS = {
    "anthropic": "claude-haiku-4-5",
    "openai": "gpt-6-luna",
    "gemini": "gemini-3.1-flash-lite",
    "deepseek": "deepseek-flash",
    "groq": "openai/gpt-oss-120b",
}
_BUMP = {"cheap": "standard", "standard": "strong", "strong": "strong"}


def bump(tier: str) -> str:
    return _BUMP.get(tier, "strong")


@dataclass
class Tiers:
    provider: str
    chat_model: str
    overrides: Mapping[str, str]
    failed: set[str] = field(default_factory=set)

    def model(self, tier: str) -> str:
        override = str(self.overrides.get(f"{tier}_model") or "").strip()
        if override and override not in self.failed:
            return override
        if tier == "cheap":
            default = CHEAP_DEFAULTS.get(self.provider)
            if default and default not in self.failed:
                return default
        return self.chat_model

    def mark_failed(self, model: str) -> None:
        if model != self.chat_model:
            self.failed.add(model)
