"""Tests for model failover (capability ``model_failover``,
services/agent/failover.py, AgentRuntime._fail_over): a model call that fails
moves the turn to the owner's backup pair once, without running a tool call
again, and the reply names the backup; with no backup, a local Ollama turn, or
a backup with no key, the error surfaces as before; a failing pair rests for
exactly what the provider asked, ten minutes for a refused key, one then five
minutes for anything else; a resting primary sends the turn straight to the
backup.

Why it exists: these are the promises the Settings text makes (nothing runs
twice, local stays local) and the ones a fake clock can pin. Fake providers
and a recording executor; no network, no model.
"""

from __future__ import annotations

from typing import Any

import pytest

from core.config import settings
from services.agent.failover import (
    AUTH_COOLDOWN_S,
    FIRST_COOLDOWN_S,
    REPEAT_COOLDOWN_S,
    Cooldowns,
    backup_pair,
)
from services.agent.providers import LLMResponse, ProviderError, ToolCall
from services.agent.runtime import AgentRuntime, PermissionEngine, PromptGuard, Tool
from services.capabilities import REGISTRY, settings_defaults
from services.capabilities.model_failover import FAILOVER_SETTINGS_DEFAULTS, KEY
from tests.conftest import use_provider
from tests.test_mcp_pin_runtime import RecordingAudit, RecordingExecutor
from tests.test_wiring import wired_app as wired_app  # noqa: F401 (fixture)

USER = "u-failover"
READ = "canvas.get_upcoming"
PRIMARY = ("gemini", "gemini-2.5-flash")
BACKUP = ("anthropic", "claude-haiku-4-5")
BACKUP_SETTINGS = {"fallback_provider": BACKUP[0], "fallback_model": BACKUP[1]}


class Source:
    def __init__(self, pair=PRIMARY, keys=("gemini", "anthropic")):
        self.pair, self.keys = pair, set(keys)

    async def llm_defaults(self):
        return self.pair

    async def llm_api_key(self, provider):
        return "k" if provider in self.keys else None


class Model:
    """Answers *responses* in order, then raises *error* if given (else "done")."""

    def __init__(self, *responses: LLMResponse, error: ProviderError | None = None) -> None:
        self.responses, self.error, self.calls = list(responses), error, 0

    async def complete(self, messages, tools=None):
        self.calls += 1
        if self.responses:
            return self.responses.pop(0)
        if self.error is not None:
            raise self.error
        return LLMResponse(content="done", usage={"input_tokens": 10, "output_tokens": 2})

    async def stream(self, messages, tools=None):
        yield "done"


def read_call(**arguments: Any) -> LLMResponse:
    return LLMResponse(content="", tool_calls=[ToolCall(id="c1", name=READ, arguments=arguments)])


def world(primary: Model, backup: Model | None = None, *, failover=BACKUP_SETTINGS, source=None):
    executor = RecordingExecutor()
    runtime = AgentRuntime(
        config=settings,
        permission_engine=PermissionEngine(),
        prompt_guard=PromptGuard(),
        tool_executor=executor,
        audit_service=RecordingAudit(),
        settings_source=source or Source(),
    )
    source = runtime._source
    use_provider(runtime, primary, pair=source.pair)
    if backup is not None:
        use_provider(runtime, backup, pair=BACKUP)
    if failover is not None:
        async def read():
            return dict(failover)

        runtime.use_failover_settings(read)
    return runtime, executor


async def chat(runtime: AgentRuntime):
    return await runtime.chat(
        messages=[{"role": "user", "content": "what is due?"}],
        tools=[Tool(name=READ, description="d", parameters={"type": "object", "properties": {}},
                    connector_type="canvas")],
        user_id=USER,
    )


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# ── the capability ────────────────────────────────────────────────────────


def test_capability_is_on_by_default_low_risk_and_claims_no_tools():
    cap = next(c for c in REGISTRY if c.key == KEY)
    assert (cap.default_enabled, cap.risk, cap.tools) == (True, "low", ())
    assert settings_defaults(KEY) == FAILOVER_SETTINGS_DEFAULTS == {
        "fallback_provider": "",
        "fallback_model": "",
    }


def test_backup_pair_needs_both_settings_and_never_takes_a_local_turn_online():
    assert backup_pair(PRIMARY, BACKUP_SETTINGS) == BACKUP
    assert backup_pair(PRIMARY, {"fallback_provider": "Anthropic", "fallback_model": ""}) is None
    assert backup_pair(PRIMARY, FAILOVER_SETTINGS_DEFAULTS) is None
    assert backup_pair(BACKUP, BACKUP_SETTINGS) is None
    assert backup_pair(("ollama", "llama3"), BACKUP_SETTINGS) is None
    assert backup_pair(("ollama", "llama3"), {"fallback_provider": "ollama", "fallback_model": "qwen3"}) == (
        "ollama",
        "qwen3",
    )
    # Ollama's cloud models run online: never a backup for a local turn.
    for cloud in ("gpt-oss:120b-cloud", "kimi-k2:cloud"):
        assert backup_pair(("ollama", "llama3"), {"fallback_provider": "ollama", "fallback_model": cloud}) is None


# ── the turn ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_failed_call_moves_the_turn_to_the_backup_once_and_no_tool_runs_twice():
    primary = Model(read_call(days=7), error=ProviderError("gemini", 503, "overloaded"))
    backup = Model(read_call(days=1), LLMResponse(content="Two things are due.", usage={"input_tokens": 5}))
    runtime, executor = world(primary, backup)
    resp = await chat(runtime)
    assert resp.content == "Two things are due."
    assert [c["arguments"] for c in executor.calls] == [{"days": 7}, {"days": 1}]
    # The primary is not asked again once the turn moved.
    assert (primary.calls, backup.calls) == (2, 2)
    assert (resp.provider, resp.model) == BACKUP
    assert resp.cost_usd is not None
    assert runtime._cooldowns.cooling(PRIMARY)


@pytest.mark.asyncio
async def test_with_no_backup_the_error_surfaces_as_before():
    error = ProviderError("gemini", 503, "overloaded")
    runtime, _ = world(Model(error=error), Model(), failover=FAILOVER_SETTINGS_DEFAULTS)
    with pytest.raises(ProviderError) as raised:
        await chat(runtime)
    assert raised.value is error


@pytest.mark.asyncio
async def test_a_local_ollama_turn_never_fails_over_to_a_cloud_backup():
    error = ProviderError("ollama", 500, "model crashed")
    backup = Model()
    runtime, _ = world(Model(error=error), backup, source=Source(pair=("ollama", "llama3")))
    with pytest.raises(ProviderError) as raised:
        await chat(runtime)
    assert raised.value is error and backup.calls == 0


@pytest.mark.asyncio
async def test_a_backup_with_no_key_leaves_the_original_error():
    error = ProviderError("gemini", 503, "overloaded")
    runtime, _ = world(Model(error=error), None, source=Source(keys=("gemini",)))
    with pytest.raises(ProviderError) as raised:
        await chat(runtime)
    assert raised.value is error


@pytest.mark.asyncio
async def test_a_failing_backup_leaves_the_original_error():
    error = ProviderError("gemini", 503, "overloaded")
    runtime, _ = world(Model(error=error), Model(error=ProviderError("anthropic", 529, "busy")))
    with pytest.raises(ProviderError) as raised:
        await chat(runtime)
    assert raised.value is error
    assert runtime._cooldowns.cooling(BACKUP)


@pytest.mark.asyncio
async def test_a_resting_primary_sends_the_turn_straight_to_the_backup():
    primary, backup = Model(), Model(LLMResponse(content="from the backup"))
    runtime, _ = world(primary, backup)
    runtime._cooldowns.failed(PRIMARY, ProviderError("gemini", 500, "down"))
    resp = await chat(runtime)
    assert (primary.calls, backup.calls) == (0, 1)
    assert resp.content == "from the backup" and (resp.provider, resp.model) == BACKUP


@pytest.mark.asyncio
async def test_a_rate_limited_turn_rests_the_pair_for_exactly_retry_after():
    clock = Clock()
    runtime, _ = world(Model(error=ProviderError("gemini", 429, "slow down", retry_after=7.5)), Model())
    runtime._cooldowns.clock = clock
    await chat(runtime)
    clock.now += 7.49
    assert runtime._cooldowns.cooling(PRIMARY)
    clock.now += 0.01
    assert not runtime._cooldowns.cooling(PRIMARY)


def test_a_changed_key_ends_every_rest():
    # The owner fixed the key a 401 rested the pair for: turns try it again.
    runtime, _ = world(Model(), Model())
    runtime._cooldowns.failed(PRIMARY, ProviderError("gemini", 401, "bad key"))
    runtime.invalidate_providers()
    assert not runtime._cooldowns.cooling(PRIMARY)


# ── the cooldowns ─────────────────────────────────────────────────────────


def test_a_refused_key_rests_the_pair_for_ten_minutes():
    clock = Clock()
    cooldowns = Cooldowns(clock)
    assert cooldowns.failed(PRIMARY, ProviderError("gemini", 401, "bad key")) == AUTH_COOLDOWN_S == 600
    clock.now += 599.9
    assert cooldowns.cooling(PRIMARY)
    clock.now += 0.1
    assert not cooldowns.cooling(PRIMARY)


def test_other_errors_rest_one_minute_then_five_and_a_success_clears_the_streak():
    clock = Clock()
    cooldowns = Cooldowns(clock)
    error = ProviderError("gemini", 500, "down")
    assert cooldowns.failed(PRIMARY, error) == FIRST_COOLDOWN_S == 60
    clock.now += 61
    assert not cooldowns.cooling(PRIMARY)
    assert cooldowns.failed(PRIMARY, error) == REPEAT_COOLDOWN_S == 300
    assert cooldowns.failed(PRIMARY, error) == REPEAT_COOLDOWN_S
    cooldowns.succeeded(PRIMARY)
    assert not cooldowns.cooling(PRIMARY)
    assert cooldowns.failed(PRIMARY, error) == FIRST_COOLDOWN_S
    # Long after the last failure, a new one starts again at a minute.
    clock.now += REPEAT_COOLDOWN_S + 1
    assert cooldowns.failed(PRIMARY, error) == FIRST_COOLDOWN_S


# ── main.py wiring ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_main_wires_the_backup_settings(session_factory, wired_app):
    from tests.conftest import make_user

    user, _ = await make_user(session_factory, "failover-wiring@example.com")
    read = wired_app.state.agent_runtime._failover_settings
    assert await read() == FAILOVER_SETTINGS_DEFAULTS
    await wired_app.state.installation.set_capability_settings(KEY, BACKUP_SETTINGS, actor_id=user.id)
    assert await read() == BACKUP_SETTINGS


@pytest.mark.asyncio
async def test_main_reads_no_backup_while_the_switch_is_off(session_factory, wired_app):
    from tests.conftest import make_user

    user, _ = await make_user(session_factory, "failover-off@example.com")
    await wired_app.state.installation.set_capabilities({KEY: False}, actor_id=user.id)
    assert await wired_app.state.agent_runtime._failover_settings() is None


@pytest.mark.asyncio
async def test_the_reply_never_names_a_model_id_the_primary_served():
    primary = Model(
        LLMResponse(content="", tool_calls=[ToolCall(id="c1", name=READ, arguments={})], served_model="gemini-2.5-flash-001"),
        error=ProviderError("gemini", 503, "overloaded"),
    )
    runtime, _ = world(primary, Model(LLMResponse(content="done")))
    resp = await chat(runtime)
    assert (resp.provider, resp.model, resp.served_model) == (*BACKUP, "")


# ── review fixes ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ProviderError("gemini", 400, "bad request"),
        ProviderError("gemini", 413, "request payload too large"),
        ProviderError("gemini", 422, "unprocessable"),
        ProviderError("anthropic", None, "the model reached its output limit (max_tokens)"),
        ProviderError("gemini", None, "the reply was blocked (SAFETY)"),
    ],
)
async def test_a_request_the_provider_turned_down_neither_fails_over_nor_rests(error):
    # It would fail the same way on the backup, and the primary is healthy.
    backup = Model()
    runtime, _ = world(Model(error=error), backup)
    with pytest.raises(ProviderError) as raised:
        await chat(runtime)
    assert raised.value is error and backup.calls == 0
    assert not runtime._cooldowns.cooling(PRIMARY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ProviderError("gemini", None, "could not reach the provider (ConnectError)", unreachable=True),
        *(ProviderError("gemini", status, "trouble") for status in (401, 403, 404, 408, 429, 500, 529)),
    ],
)
async def test_provider_trouble_moves_the_turn_and_rests_the_pair(error):
    runtime, _ = world(Model(error=error), Model(LLMResponse(content="from the backup")))
    resp = await chat(runtime)
    assert resp.content == "from the backup"
    assert runtime._cooldowns.cooling(PRIMARY)


@pytest.mark.asyncio
async def test_a_backup_that_cannot_see_the_picture_is_skipped_and_not_rested():
    from services.agent.providers import create_provider

    deepseek = ("deepseek", "deepseek-chat")
    error = ProviderError("gemini", 503, "overloaded")
    runtime, _ = world(
        Model(error=error), None,
        failover={"fallback_provider": deepseek[0], "fallback_model": deepseek[1]},
        source=Source(keys=("gemini", "deepseek")),
    )
    use_provider(runtime, create_provider(*deepseek, api_key="k"), pair=deepseek)
    with pytest.raises(ProviderError) as raised:
        await runtime.chat(
            messages=[{"role": "user", "content": [
                {"type": "text", "text": "what is this?"},
                {"type": "image", "media_type": "image/png", "data": "iVBORw0KGgo="},
            ]}],
            tools=[],
            user_id=USER,
        )
    assert raised.value is error
    assert not runtime._cooldowns.cooling(deepseek)


def test_failures_in_one_outage_do_not_escalate_until_the_rest_is_over():
    clock = Clock()
    cooldowns = Cooldowns(clock)
    error = ProviderError("gemini", 503, "overloaded")
    assert cooldowns.failed(PRIMARY, error) == FIRST_COOLDOWN_S
    clock.now += 0.2  # another turn's call, failing in the same outage
    cooldowns.failed(PRIMARY, error)
    clock.now += FIRST_COOLDOWN_S - 0.2
    assert not cooldowns.cooling(PRIMARY)  # still the one-minute rest
    # Failing again once that rest is over is a repeat.
    assert cooldowns.failed(PRIMARY, error) == REPEAT_COOLDOWN_S


@pytest.mark.asyncio
async def test_a_stop_during_the_backups_call_does_not_rest_the_backup():
    from services.agent import cancel as agent_cancel

    class StoppedBackup(Model):
        async def complete(self, messages, tools=None):
            self.calls += 1
            agent_cancel.request_cancel(USER)
            raise ProviderError("anthropic", None, "stopped mid-call")

    runtime, _ = world(Model(error=ProviderError("gemini", 503, "overloaded")), StoppedBackup())
    try:
        resp = await chat(runtime)
    finally:
        agent_cancel.clear(USER)
    assert resp.stopped
    assert not runtime._cooldowns.cooling(BACKUP)


@pytest.mark.asyncio
async def test_unattended_and_team_member_turns_never_fail_over():
    from services.agent.unattended import UnattendedRun

    run = UnattendedRun(label="Canvas", origin="schedule:1", reads=frozenset({READ}), trusted_text="what is due?")
    for kwargs in ({"unattended": run}, {"team_member": True}):
        error = ProviderError("gemini", 503, "overloaded")
        backup = Model()
        runtime, _ = world(Model(error=error), backup)
        with pytest.raises(ProviderError) as raised:
            await runtime.chat(
                messages=[{"role": "user", "content": "what is due?"}],
                tools=[Tool(name=READ, description="d", parameters={"type": "object", "properties": {}},
                            connector_type="canvas")],
                user_id=USER,
                **kwargs,
            )
        assert raised.value is error and backup.calls == 0, kwargs
        # Nor does a resting primary send them to the backup.
        runtime2, _ = world(Model(LLMResponse(content="from the primary")), Model())
        runtime2._cooldowns.failed(PRIMARY, error)
        resp = await runtime2.chat(
            messages=[{"role": "user", "content": "what is due?"}], tools=[], user_id=USER, **kwargs
        )
        assert resp.content == "from the primary", kwargs


@pytest.mark.asyncio
async def test_a_failed_over_turn_costs_each_call_on_its_own_model():
    from services.usage.pricing import estimate_turn_cost_usd

    first = {"input_tokens": 1000, "output_tokens": 100}
    second = {"input_tokens": 2000, "output_tokens": 50}
    primary = Model(
        LLMResponse(content="", tool_calls=[ToolCall(id="c1", name=READ, arguments={})], usage=first),
        error=ProviderError("gemini", 503, "overloaded"),
    )
    runtime, _ = world(primary, Model(LLMResponse(content="done", usage=second)))
    resp = await chat(runtime)
    expected = estimate_turn_cost_usd(*PRIMARY, first) + estimate_turn_cost_usd(*BACKUP, second)
    assert resp.cost_usd == pytest.approx(expected)
    # Priced on the backup alone, the same tokens would cost something else.
    assert resp.cost_usd != pytest.approx(estimate_turn_cost_usd(*BACKUP, {"input_tokens": 3000, "output_tokens": 150}))


@pytest.mark.asyncio
async def test_a_turn_on_its_own_model_leaves_the_cost_to_the_pricing():
    runtime, _ = world(Model(LLMResponse(content="done", usage={"input_tokens": 5})), Model())
    assert (await chat(runtime)).cost_usd is None


@pytest.mark.asyncio
async def test_the_backups_lease_ends_with_the_turn():
    runtime, _ = world(Model(error=ProviderError("gemini", 503, "overloaded")), Model())
    await chat(runtime)
    assert runtime._leases == {}


@pytest.mark.asyncio
async def test_the_hidden_data_row_names_both_providers_after_a_failover(monkeypatch):
    import services.agent.runtime as runtime_module

    named: list[str] = []

    async def record(audit, user_id, provider, egress):
        named.append(provider)

    monkeypatch.setattr(runtime_module, "record_hidden", record)
    runtime, _ = world(Model(error=ProviderError("gemini", 503, "overloaded")), Model())
    await chat(runtime)
    assert named == ["gemini and anthropic"]


# ── second review ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_failed_over_turn_on_an_unpriced_model_stores_no_exact_cost():
    from services.usage.pricing import estimate_turn_cost_usd

    unpriced = ("anthropic", "claude-unlisted-9")
    assert estimate_turn_cost_usd(*unpriced, {"input_tokens": 1000}) is None
    runtime, _ = world(
        Model(error=ProviderError("gemini", 503, "overloaded")), None,
        failover={"fallback_provider": unpriced[0], "fallback_model": unpriced[1]},
    )
    use_provider(runtime, Model(LLMResponse(content="done", usage={"input_tokens": 1000})), pair=unpriced)
    resp = await chat(runtime)
    assert resp.content == "done" and resp.cost_usd is None


@pytest.mark.asyncio
async def test_a_resting_primary_keeps_a_picture_turn_the_backup_cannot_see():
    from services.agent.providers import create_provider

    deepseek = ("deepseek", "deepseek-chat")
    primary = Model(LLMResponse(content="from the primary"))
    runtime, _ = world(
        primary, None,
        failover={"fallback_provider": deepseek[0], "fallback_model": deepseek[1]},
        source=Source(keys=("gemini", "deepseek")),
    )
    use_provider(runtime, create_provider(*deepseek, api_key="k"), pair=deepseek)
    runtime._cooldowns.failed(PRIMARY, ProviderError("gemini", 503, "overloaded"))
    resp = await runtime.chat(
        messages=[{"role": "user", "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image", "media_type": "image/png", "data": "iVBORw0KGgo="},
        ]}],
        tools=[],
        user_id=USER,
    )
    assert resp.content == "from the primary" and primary.calls == 1


@pytest.mark.asyncio
async def test_a_key_refused_as_a_bad_request_fails_over_and_rests_ten_minutes():
    clock = Clock()
    error = ProviderError("gemini", 400, "API key not valid", key_refused=True)
    runtime, _ = world(Model(error=error), Model(LLMResponse(content="from the backup")))
    runtime._cooldowns.clock = clock
    assert (await chat(runtime)).content == "from the backup"
    clock.now += AUTH_COOLDOWN_S - 0.1
    assert runtime._cooldowns.cooling(PRIMARY)
