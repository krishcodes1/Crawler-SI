"""Model failover: which backup (provider, model) pair a turn may switch to
when its model call fails, and how long a failing pair rests before turns
try it again (``Cooldowns``).

Why it exists: a provider outage, a rate limit or a revoked key used to end
every turn with an error even when the owner had a key for another provider.
The owner names one backup pair (capability ``model_failover``); the runtime
switches a turn to it at a failed model call, never by running a tool call
again (AgentRuntime._fail_over). Two rules are Crawler's own: a turn on a
local Ollama model never fails over to a cloud provider (the owner chose
local for privacy), and a cooldown is only as long as the provider asked for
or the fixed steps below, never a guess. Cooldowns live in memory, per
process. Stdlib only.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Mapping, Optional

Pair = tuple[str, str]

# A key the provider refused or an account it will not bill: the pair is
# left alone for ten minutes (the owner has to fix something).
AUTH_STATUSES = frozenset({401, 402, 403})
AUTH_COOLDOWN_S = 600.0
# Any other failure: a minute; again within REPEAT_COOLDOWN_S of the last
# failure, with no success since, five minutes (the cap).
FIRST_COOLDOWN_S = 60.0
REPEAT_COOLDOWN_S = 300.0


def backup_pair(primary: Pair, settings: Mapping[str, Any]) -> Optional[Pair]:
    """The owner's backup pair for a turn on *primary*, or None: none set
    (both a provider and a model are needed), the same pair, or a cloud
    backup for a local Ollama turn."""
    name = str(settings.get("fallback_provider") or "").strip().lower()
    model = str(settings.get("fallback_model") or "").strip()
    if not name or not model or (name, model) == primary:
        return None
    if primary[0] == "ollama" and name != "ollama":
        return None
    return name, model


class Cooldowns:
    """How long each failing (provider, model) pair rests. ``failed`` starts
    or extends a rest from the error, ``succeeded`` forgets the pair (its
    failure streak ends), ``cooling`` says whether it is still resting."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        # pair -> (resting until, when it last failed with a plain error)
        self._state: dict[Pair, tuple[float, Optional[float]]] = {}

    def cooling(self, pair: Pair) -> bool:
        state = self._state.get(pair)
        return state is not None and state[0] > self.clock()

    def failed(self, pair: Pair, error: Any) -> float:
        """Rest *pair* after *error* (a ProviderError) and return the
        seconds: exactly the provider's ``retry_after`` when it named one,
        AUTH_COOLDOWN_S for a refused key or account, else FIRST_COOLDOWN_S,
        or REPEAT_COOLDOWN_S for a repeat within REPEAT_COOLDOWN_S."""
        now = self.clock()
        until, last_plain = self._state.get(pair, (0.0, None))
        retry_after = getattr(error, "retry_after", None)
        plain_at: Optional[float] = last_plain
        if getattr(error, "status_code", None) in AUTH_STATUSES:
            wait = AUTH_COOLDOWN_S
        elif retry_after is not None:
            wait = max(float(retry_after), 0.0)
        else:
            repeat = last_plain is not None and now - last_plain <= REPEAT_COOLDOWN_S
            wait = REPEAT_COOLDOWN_S if repeat else FIRST_COOLDOWN_S
            plain_at = now
        # A shorter rest never cuts a longer one short (a refused key's).
        self._state[pair] = (max(until, now + wait), plain_at)
        return wait

    def succeeded(self, pair: Pair) -> None:
        self._state.pop(pair, None)

    def clear(self) -> None:
        """Forget every pair (the owner changed a key or the default)."""
        self._state.clear()
