"""Model failover: which backup (provider, model) pair a turn may switch to
when its model call fails, and how long a failing pair rests before turns
try it again (``Cooldowns``).

Why it exists: a provider outage, a rate limit or a revoked key used to end
every turn with an error even when the owner had a key for another provider.
The owner names one backup pair (capability ``model_failover``); the runtime
switches a turn to it at a failed model call, never by running a tool call
again (AgentRuntime._fail_over), and only when the provider itself is in
trouble (``provider_trouble``): a request it turned down would fail the same
way on the backup. Two rules are Crawler's own: a turn on a local Ollama
model never fails over to a cloud provider or one of Ollama's cloud models
(the owner chose local for privacy), and a cooldown is only as long as the
provider asked for or the fixed steps below, never a guess. Cooldowns live
in memory, per process. Stdlib only.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Mapping, Optional

from services.security.egress import OLLAMA_CLOUD_SUFFIXES

Pair = tuple[str, str]

# A key the provider refused or an account it will not bill (``key_refused``):
# the pair is left alone for ten minutes (the owner has to fix something).
AUTH_STATUSES = frozenset({401, 402, 403})
AUTH_COOLDOWN_S = 600.0
# Any other failure: a minute; again within REPEAT_COOLDOWN_S of the last
# failure, with no success since, five minutes (the cap).
FIRST_COOLDOWN_S = 60.0
REPEAT_COOLDOWN_S = 300.0
# The statuses that say the provider, not the request, is the problem: the
# key or account refused, the model not found, a timeout, a rate limit;
# any 5xx (529 overloaded included) too.
TROUBLE_STATUSES = frozenset({401, 402, 403, 404, 408, 429})
# Ollama names the models it runs online, not on this computer, like this.


def key_refused(error: Any) -> bool:
    """Whether *error* (a ProviderError) is the provider refusing the key or
    the account: HTTP 401/402/403, or a 400 whose structured error says so
    (``ProviderError.key_refused``: Gemini's API_KEY_INVALID, Anthropic's
    credit balance)."""
    return getattr(error, "status_code", None) in AUTH_STATUSES or bool(getattr(error, "key_refused", False))


def provider_trouble(error: Any) -> bool:
    """Whether *error* (a ProviderError) says the provider is down,
    unreachable, rate limited or refusing the key or model: the only
    failures that rest a pair or move a turn. A request turned down (400,
    413, 422, a context or output limit, a safety block, a blank reply)
    would fail the same way anywhere, so it surfaces as before."""
    if getattr(error, "unreachable", False) or key_refused(error):
        return True
    status = getattr(error, "status_code", None)
    return isinstance(status, int) and (status in TROUBLE_STATUSES or status >= 500)


def _local(pair: Pair) -> bool:
    return pair[0] == "ollama" and not pair[1].endswith(OLLAMA_CLOUD_SUFFIXES)


def backup_pair(primary: Pair, settings: Mapping[str, Any]) -> Optional[Pair]:
    """The owner's backup pair for a turn on *primary*, or None: none set
    (both a provider and a model are needed), the same pair, or anything
    but a local model for an Ollama turn (an Ollama cloud model included)."""
    name = str(settings.get("fallback_provider") or "").strip().lower()
    model = str(settings.get("fallback_model") or "").strip()
    if not name or not model or (name, model) == primary:
        return None
    if primary[0] == "ollama" and not _local((name, model)):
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
        or REPEAT_COOLDOWN_S for a repeat within REPEAT_COOLDOWN_S of the last
        once that rest is over (while it lasts, the rest is left as it is
        and what is left of it returned)."""
        now = self.clock()
        until, last_plain = self._state.get(pair, (0.0, None))
        retry_after = getattr(error, "retry_after", None)
        plain_at: Optional[float] = last_plain
        if key_refused(error):
            wait = AUTH_COOLDOWN_S
        elif retry_after is not None:
            wait = max(float(retry_after), 0.0)
        elif until > now:
            # Another call failing in the same outage, while the pair
            # already rests: the rest stands as it is.
            return until - now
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
