"""The apply turn's stand-in model (``ScriptedProvider``): its first answer
asks for exactly the checked proposals' calls, every later one ends the turn.

Why it exists: checked proposals run through one ordinary turn
(``AgentRuntime.chat(scripted=...)``), so the permission check, standing
consent, the taint gate, call checks, cards and audit rows decide them with
no second implementation (spec §4.7). Only the model is scripted.
"""

from __future__ import annotations

from typing import Any

from services.agent.providers import LLMProvider, LLMResponse, ToolCall

# The apply turn's closing text; the team's reply is written from its
# results, never from this.
DONE = "Done."


class ScriptedProvider(LLMProvider):
    """The apply turn's stand-in model: asks for exactly the checked calls,
    then stops."""

    _provider_name = "scripted"

    def __init__(self, calls: list[ToolCall]) -> None:
        self._calls = list(calls)
        self._asked = False

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> LLMResponse:
        if self._asked:
            return LLMResponse(content=DONE)
        self._asked = True
        return LLMResponse(content="", tool_calls=list(self._calls))

    # Unannotated, as every provider's: the abstract one is typed as a coroutine.
    async def stream(self, messages, tools=None, **kwargs):
        yield DONE
