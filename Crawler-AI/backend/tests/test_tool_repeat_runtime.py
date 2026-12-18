"""Tests for the repeat-call guard (backlog B5): the third identical call in a
turn is not run and the model reads a fixed note instead; the fifth ends the
turn with a fixed line and the model's account of where it stands; other
arguments, the same arguments in another key order excepted, start their own
count; browser and desktop calls are never counted; an unattended turn is
guarded the same way.

Why it exists: a model that keeps asking for the same read burns the turn's
rounds and the owner's money for nothing. A scripted model, a recording
executor and audit; no network, no model.
"""

from __future__ import annotations

from typing import Any

import pytest

from core.config import settings
from services.agent.providers import LLMResponse, ToolCall
from services.agent.runtime import (
    REPEAT_LIMIT_POLICY,
    REPEAT_NOTE,
    REPEAT_POLICY,
    REPEAT_STOP_REPLY,
    AgentRuntime,
    PermissionEngine,
    PromptGuard,
    Tool,
)
from services.agent.unattended import UnattendedRun
from tests.conftest import use_provider
from tests.test_agent_runtime_vision import RecordingProvider
from tests.test_mcp_pin_runtime import RecordingAudit, RecordingExecutor

USER = "u-repeat"
READ = "canvas.get_upcoming"
ACT = "browser.act"


def _tool(name: str) -> Tool:
    return Tool(
        name=name,
        description=f"{name} for the test.",
        parameters={"type": "object", "properties": {}},
        connector_type=name.split(".")[0],
    )


def calls(*items: tuple[str, dict[str, Any]]) -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=[ToolCall(id=f"c{i}", name=n, arguments=a) for i, (n, a) in enumerate(items)],
    )


def same(n: int, name: str = READ, **arguments: Any) -> list[LLMResponse]:
    """*n* rounds, each one call to *name* with *arguments*."""
    return [calls((name, dict(arguments))) for _ in range(n)]


class World:
    def __init__(self, *responses: LLMResponse) -> None:
        self.audit = RecordingAudit()
        self.executor = RecordingExecutor()
        self.model = RecordingProvider(list(responses))
        self.runtime = AgentRuntime(
            config=settings,
            permission_engine=PermissionEngine(),
            prompt_guard=PromptGuard(),
            tool_executor=self.executor,
            audit_service=self.audit,
        )
        use_provider(self.runtime, self.model)

    async def chat(self, tools: list[str] = (READ,), **kwargs: Any):
        return await self.runtime.chat(
            messages=[{"role": "user", "content": "what is due?"}],
            tools=[_tool(t) for t in tools],
            user_id=USER,
            **kwargs,
        )

    def blocked_policies(self) -> list[str]:
        return [r["policy"] for r in self.audit.rows("tool_blocked")]


@pytest.mark.asyncio
async def test_the_third_identical_call_is_refused_with_the_note_and_not_run():
    w = World(*same(3, days=7), LLMResponse(content="Two things are due."))
    resp = await w.chat()
    assert len(w.executor.calls) == 2
    assert resp.tool_calls[2]["result"]["error"] == REPEAT_NOTE
    assert [b.policy for b in resp.blocked_actions] == [REPEAT_POLICY]
    assert w.blocked_policies() == [REPEAT_POLICY]
    assert resp.content == "Two things are due."


@pytest.mark.asyncio
async def test_the_fifth_identical_call_ends_the_turn_with_a_wrap_up():
    w = World(*same(5, days=7), LLMResponse(content="Two things are due; I could not read the third."))
    resp = await w.chat()
    assert len(w.executor.calls) == 2
    assert [b.policy for b in resp.blocked_actions] == [REPEAT_POLICY, REPEAT_POLICY, REPEAT_LIMIT_POLICY]
    assert REPEAT_LIMIT_POLICY in w.blocked_policies()
    # The wrap-up call is offered no tools, and the reply leads with the fixed line.
    assert len(w.model.calls) == 6 and w.model.calls[-1]["tools"] is None
    assert resp.content == f"{REPEAT_STOP_REPLY}\n\nTwo things are due; I could not read the third."


@pytest.mark.asyncio
async def test_the_fifth_call_in_one_round_skips_the_rest_of_the_round():
    round_ = calls(*[(READ, {"days": 7})] * 5, (READ, {"days": 1}))
    w = World(round_, LLMResponse(content="So far: two things."))
    resp = await w.chat()
    assert len(w.executor.calls) == 2
    assert resp.content.startswith(REPEAT_STOP_REPLY)
    # The call after the fifth was never run, and is on the audit trail.
    assert w.blocked_policies() == [REPEAT_POLICY, REPEAT_POLICY, REPEAT_LIMIT_POLICY, REPEAT_LIMIT_POLICY]


@pytest.mark.asyncio
async def test_different_arguments_do_not_count_but_key_order_does_not_matter():
    w = World(
        calls((READ, {"days": 7, "course": "a"})),
        calls((READ, {"course": "a", "days": 7})),
        calls((READ, {"days": 1})),
        calls((READ, {"days": 2})),
        calls((READ, {"days": 3})),
        calls((READ, {"course": "a", "days": 7})),
        LLMResponse(content="done"),
    )
    resp = await w.chat()
    assert len(w.executor.calls) == 5
    assert [b.policy for b in resp.blocked_actions] == [REPEAT_POLICY]


@pytest.mark.asyncio
async def test_browser_act_is_never_counted():
    w = World(*same(5, ACT, action="press", key="ArrowDown"), LLMResponse(content="Scrolled."))
    resp = await w.chat(tools=[ACT])
    assert [c["tool"] for c in w.executor.calls] == [ACT] * 5
    assert resp.blocked_actions == []
    assert resp.content == "Scrolled."


@pytest.mark.asyncio
async def test_an_unattended_turn_is_guarded_too():
    run = UnattendedRun(
        label="Canvas", origin="schedule:1", reads=frozenset({READ}), trusted_text="what is due?",
        max_rounds=8,
    )
    w = World(*same(5, days=7), LLMResponse(content="Two things are due."))
    resp = await w.chat(unattended=run)
    assert len(w.executor.calls) == 2
    assert resp.content.startswith(REPEAT_STOP_REPLY)
    assert [b.policy for b in resp.blocked_actions][-1] == REPEAT_LIMIT_POLICY


@pytest.mark.asyncio
async def test_each_account_of_a_connector_has_its_own_count():
    # Three mailboxes read with the same query are three different calls.
    names = [f"gmail__{c * 8}.list_messages" for c in "abc"]
    w = World(calls(*[(n, {"query": "is:unread"}) for n in names]), LLMResponse(content="done"))
    resp = await w.chat(tools=names)
    assert [c["tool"] for c in w.executor.calls] == names
    assert resp.blocked_actions == []


@pytest.mark.asyncio
async def test_a_write_that_ran_lets_the_model_read_again():
    # list, create, list, create, list: checking each write landed is no loop.
    w = World(
        calls(("reminders.list", {})),
        calls(("reminders.create", {"text": "a", "at": "9:00"})),
        calls(("reminders.list", {})),
        calls(("reminders.create", {"text": "b", "at": "10:00"})),
        calls(("reminders.list", {})),
        LLMResponse(content="done"),
    )
    resp = await w.chat(tools=["reminders.list", "reminders.create"])
    ran = [c["tool"] for c in w.executor.calls]
    assert ran.count("reminders.list") == 3 and ran.count("reminders.create") == 2
    assert resp.blocked_actions == []


@pytest.mark.asyncio
async def test_writes_are_still_counted_across_reads():
    w = World(
        *[calls(("reminders.create", {"text": "a"}), ("reminders.list", {})) for _ in range(3)],
        LLMResponse(content="done"),
    )
    resp = await w.chat(tools=["reminders.list", "reminders.create"])
    assert [c["tool"] for c in w.executor.calls].count("reminders.create") == 2
    assert [b.policy for b in resp.blocked_actions] == [REPEAT_POLICY]


@pytest.mark.asyncio
async def test_a_browser_read_between_repeated_searches_does_not_reset_them():
    w = World(
        *[r for _ in range(3) for r in (calls(("web.search", {"q": "x"})), calls(("browser.read", {})))][:5],
        LLMResponse(content="done"),
    )
    resp = await w.chat(tools=["web.search", "browser.read"])
    assert [c["tool"] for c in w.executor.calls].count("web.search") == 2
    assert [b.policy for b in resp.blocked_actions] == [REPEAT_POLICY]


@pytest.mark.asyncio
async def test_a_watch_created_between_lists_lets_the_model_list_again():
    w = World(
        calls(("watch.list", {})),
        calls(("watch.create", {"url": "https://a.example", "label": "a"})),
        calls(("watch.list", {})),
        calls(("watch.create", {"url": "https://b.example", "label": "b"})),
        calls(("watch.list", {})),
        LLMResponse(content="done"),
    )
    resp = await w.chat(tools=["watch.list", "watch.create"])
    assert [c["tool"] for c in w.executor.calls].count("watch.list") == 3
    assert resp.blocked_actions == []
