"""Tests for the background model (backlog B6, services/automation/turns.py):
a scheduled or trigger run asks the provider's cheap model (the team's tier
table, the owner's agent_team cheap_model honoured) unless the owner names a
background_model, which is used exactly; an errand keeps the chat model and an
Ollama install its own; a cheap model that fails before anything ran is given
up for the chat model once, and never once a tool call was recorded.

Why it exists: a background run nobody watches should not cost chat-model
rates, and falling back must never run a tool twice. A fake runtime and
in-memory SQLite; no network, no model.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

import pytest

from services.agent.providers import ProviderError
from services.agent.runtime import AgentResponse, Tool
from services.automation.runner import UnattendedRequest
from services.automation.turns import UnattendedTurnRunner
from services.capabilities.scheduled_tasks import SCHEDULE_SETTINGS_DEFAULTS
from tests.conftest import make_user

CHAT = ("anthropic", "claude-sonnet-4-6")
CHEAP = "claude-haiku-4-5"


class Runtime:
    """Resolves the account's pair to *default*; each chat() call pops the
    next of *outcomes* (an exception is raised, after recording *ran* tool
    calls into the sink), else answers "Done."."""

    def __init__(self, default=CHAT, outcomes=(), ran: int = 0) -> None:
        self.default, self.outcomes, self.ran = default, list(outcomes), ran
        self.calls: list[dict[str, Any]] = []

    async def resolve_turn_provider(self, provider: Optional[str], model: Optional[str]):
        return (provider or self.default[0], model or self.default[1])

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, Exception):
            for n in range(self.ran):
                kwargs["usage_sink"].tool_calls.append({"tool_call_id": f"c{n}", "name": "canvas.get_upcoming"})
            raise outcome
        return AgentResponse(content="Done.", provider=kwargs["llm_provider"] or "", model=kwargs["llm_model"] or "")


def runner(session_factory, runtime, *, settings=None, team=None) -> UnattendedTurnRunner:
    async def build_context(user, db, conversation):
        return SimpleNamespace(tools=[Tool(name="canvas.get_upcoming", description="d", parameters={},
                                           connector_type="canvas")],
                               memory_block=None, permissions_text="<permissions>p</permissions>")

    async def settings_source():
        return {**SCHEDULE_SETTINGS_DEFAULTS, **(settings or {})}

    async def team_source():
        return team or {}

    from api.routes.agent import _usage_columns

    return UnattendedTurnRunner(
        runtime=lambda: runtime,
        session_factory=session_factory,
        build_context=build_context,
        usage_columns=_usage_columns,
        settings=settings_source,
        team_settings=team_source,
    )


async def run(session_factory, runtime, origin="schedule:abc", **kwargs):
    user, _ = await make_user(session_factory, f"bg-{len(origin)}-{id(runtime)}@example.com")
    request = UnattendedRequest(
        user_id=str(user.id), origin=origin, label="Canvas", prompt="What is due?",
        reads=("canvas.get_upcoming",), run_id="run-1",
    )
    return await runner(session_factory, runtime, **kwargs).run(request)


def models(runtime: Runtime) -> list[tuple[Any, Any]]:
    return [(c["llm_provider"], c["llm_model"]) for c in runtime.calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["schedule:abc", "trigger:abc"])
async def test_a_background_run_uses_the_cheap_model(session_factory, origin):
    runtime = Runtime()
    outcome = await run(session_factory, runtime, origin)
    assert models(runtime) == [(CHAT[0], CHEAP)]
    assert (outcome.provider, outcome.model) == (CHAT[0], CHEAP)


@pytest.mark.asyncio
async def test_the_owners_background_model_is_used_exactly(session_factory):
    runtime = Runtime()
    await run(session_factory, runtime, settings={"background_model": "claude-opus-4-1"})
    assert models(runtime) == [(CHAT[0], "claude-opus-4-1")]


@pytest.mark.asyncio
async def test_the_teams_cheap_model_override_is_honoured(session_factory):
    runtime = Runtime()
    await run(session_factory, runtime, team={"cheap_model": "claude-3-5-haiku"})
    assert models(runtime) == [(CHAT[0], "claude-3-5-haiku")]


@pytest.mark.asyncio
async def test_an_errand_keeps_the_chat_model(session_factory):
    runtime = Runtime()
    await run(session_factory, runtime, origin="errand:abc")
    # The account's own choice, passed as before (None follows the install).
    assert models(runtime) == [(None, None)]


@pytest.mark.asyncio
async def test_an_ollama_install_keeps_its_own_model(session_factory):
    runtime = Runtime(default=("ollama", "llama3"))
    await run(session_factory, runtime)
    assert models(runtime) == [("ollama", "llama3")]


@pytest.mark.asyncio
async def test_a_failed_cheap_model_is_retried_once_on_the_chat_model(session_factory):
    runtime = Runtime(outcomes=[ProviderError("anthropic", 404, "no such model")])
    outcome = await run(session_factory, runtime)
    assert models(runtime) == [(CHAT[0], CHEAP), CHAT]
    assert outcome.status == "ok" and (outcome.provider, outcome.model) == CHAT


@pytest.mark.asyncio
async def test_the_chat_model_failing_too_is_a_failed_run(session_factory):
    error = ProviderError("anthropic", 529, "busy")
    runtime = Runtime(outcomes=[error, error])
    outcome = await run(session_factory, runtime)
    assert len(runtime.calls) == 2 and outcome.status == "failed"


@pytest.mark.asyncio
async def test_no_retry_once_a_tool_call_was_recorded(session_factory):
    runtime = Runtime(outcomes=[ProviderError("anthropic", 529, "busy")], ran=1)
    outcome = await run(session_factory, runtime)
    assert models(runtime) == [(CHAT[0], CHEAP)]
    assert outcome.status == "failed"


@pytest.mark.asyncio
async def test_a_runs_exact_cost_is_stored_with_its_reply(session_factory):
    # A team ran it: each call priced on its own model, kept as reported.
    import uuid

    from models.conversation import Message

    class Team(Runtime):
        async def chat(self, **kwargs):
            response = await super().chat(**kwargs)
            response.cost_usd = 0.0042
            return response

    outcome = await run(session_factory, Team())
    async with session_factory() as session:
        row = await session.get(Message, uuid.UUID(outcome.message_id))
    assert row.cost_usd == pytest.approx(0.0042) == outcome.cost_usd
