"""Tests for the per-person daily spend cap (capability ``daily_spend_cap``,
backlog B2, services/usage/budget.py, AgentRuntime.chat): today's spend is the
figure /usage shows for today, counted from midnight in the person's time
zone; a turn that starts at or over the limit makes no model call, answers
the fixed sentence and writes one ``daily_budget_reached`` row; a turn
resumed after an approval over the limit ends on one fixed line after the
approved call ran; a team member's and an apply turn still run; the 80% line
is added once a day; /budget answers on the web chat, Telegram and Slack, and
Telegram's /usage counts today in the same zone; with the capability off
there is no cap; a background run over the cap is skipped
("skipped_daily_budget") before it writes a conversation.

Why it exists: the cap is the promise that one person cannot spend past the
owner's limit in a day, and the refusal must cost nothing. Fake providers,
an in-memory SQLite and recording channels; no network, no model.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from core.config import settings
from models.conversation import Conversation, Message, MessageRole
from services.agent.providers import LLMResponse, ToolCall
from services.agent.runtime import AgentRuntime, ApprovedStep, PermissionEngine, PromptGuard, Tool
from services.agent.team.scripted import ScriptedProvider
from services.capabilities import REGISTRY, settings_defaults
from services.capabilities.daily_spend_cap import DAILY_SPEND_SETTINGS_DEFAULTS, KEY
from services.usage import usage_summary
from services.usage import budget as budget_mod
from services.usage.budget import DailyBudget, budget_text, daily_budget
from tests.conftest import make_user, telegram_dm, use_provider
from tests.test_mcp_pin_runtime import RecordingAudit, RecordingExecutor
from tests.test_tutor_routes import NoCallProvider, runtime_override  # noqa: F401 (fixture)
from tests.test_wiring import wired_app  # noqa: F401 (fixture)

REFUSAL = (
    "You've reached today's AI budget of $5.00, so I've stopped for today. "
    "The owner can raise it in Settings → Permissions."
)
WARNING = "You've used 80% of today's $5.00 AI budget."
SKIP = (
    "Skipped: today's AI budget of $5.00 is used up. It resets at midnight your time; "
    "the owner can raise it in Settings → Permissions."
)
STOPPED_THERE = "You've reached today's AI budget of $5.00, so I've stopped there."
# 280,000 input tokens on gemini-3.5-flash ($1.50 a million) is $0.42.
PAIR = ("gemini", "gemini-3.5-flash")


class Installation:
    """The two reads daily_budget makes of the installation service."""

    def __init__(self, on: bool = True, cents: int = 500) -> None:
        self.on, self.cents = on, cents

    async def enabled_keys(self) -> frozenset[str]:
        return frozenset({KEY}) if self.on else frozenset()

    async def capability_settings(self, key: str) -> dict[str, Any]:
        assert key == KEY
        return {"daily_limit_cents": self.cents}


class Model:
    """Answers "Here you go." and counts its calls."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, messages, tools=None):
        self.calls += 1
        return LLMResponse(content="Here you go.", usage={"input_tokens": 1000, "output_tokens": 10})

    async def stream(self, messages, tools=None):
        yield "Here you go."


def runtime_with(budget: DailyBudget | None, model: Model | None = None) -> tuple[AgentRuntime, RecordingAudit]:
    audit = RecordingAudit()
    rt = AgentRuntime(
        config=settings,
        permission_engine=PermissionEngine(),
        prompt_guard=PromptGuard(),
        tool_executor=RecordingExecutor(),
        audit_service=audit,
    )
    use_provider(rt, model or Model())

    async def read(user_id: str) -> DailyBudget | None:
        return budget

    rt.use_daily_budget(read)
    return rt, audit


async def chat(rt: AgentRuntime, user_id: str = "u-budget", **kwargs: Any):
    return await rt.chat(
        messages=[{"role": "user", "content": "What is on today?"}], tools=[], user_id=user_id, **kwargs
    )


async def spend(
    session_factory, user_id: uuid.UUID, tokens: int, at: datetime, cost_usd: Optional[float] = None
) -> None:
    """An assistant reply of *tokens* input tokens on PAIR, written at *at*
    (with its exact cost, when it has one)."""
    async with session_factory() as session:
        conversation = Conversation(user_id=user_id, title="Budget")
        session.add(conversation)
        await session.flush()
        session.add(
            Message(
                conversation_id=conversation.id,
                role=MessageRole.assistant,
                content="ok",
                input_tokens=tokens,
                output_tokens=0,
                llm_provider=PAIR[0],
                llm_model=PAIR[1],
                cost_usd=cost_usd,
                created_at=at,
            )
        )
        await session.commit()


@pytest.fixture(autouse=True)
def _fresh_warnings():
    budget_mod._warned.clear()
    yield
    budget_mod._warned.clear()


# ── the capability ────────────────────────────────────────────────────────


def test_capability_is_on_by_default_low_risk_with_a_five_dollar_limit():
    cap = next(c for c in REGISTRY if c.key == KEY)
    assert (cap.default_enabled, cap.risk, cap.tools) == (True, "low", ())
    assert settings_defaults(KEY) == DAILY_SPEND_SETTINGS_DEFAULTS == {"daily_limit_cents": 500}


# ── today's spend ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_todays_spend_is_the_usage_figure_from_midnight_in_the_persons_zone(session_factory):
    user, _ = await make_user(session_factory, "budget-zone@example.com")
    async with session_factory() as session:
        row = await session.get(type(user), user.id)
        row.timezone = "America/New_York"
        await session.commit()
    now = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)  # 10:00 in New York
    # 23:00 on the 8th in New York: yesterday there, though today in UTC.
    await spend(session_factory, user.id, 1_000_000, datetime(2026, 12, 9, 4, 0, tzinfo=timezone.utc))
    # 01:00 on the 9th in New York.
    await spend(session_factory, user.id, 280_000, datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc))

    async with session_factory() as session:
        state = await daily_budget(session, Installation(), str(user.id), now=now)
        from zoneinfo import ZoneInfo

        shown = await usage_summary(session, user.id, now=now, tz=ZoneInfo("America/New_York"))
    assert state == DailyBudget(pytest.approx(0.42), 5.0, "2026-12-09")
    assert state.spent_usd == pytest.approx(shown["windows"]["today"]["estimated_cost_usd"])


@pytest.mark.asyncio
async def test_a_reply_with_its_exact_cost_counts_at_that_cost(session_factory):
    # A failed-over or team turn ran on more than one model: its stored cost
    # counts, not its tokens priced on the last one.
    user, _ = await make_user(session_factory, "budget-exact@example.com")
    now = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
    await spend(session_factory, user.id, 1_000_000, now - timedelta(hours=1), cost_usd=0.9)
    async with session_factory() as session:
        state = await daily_budget(session, Installation(), str(user.id), now=now)
    assert state.spent_usd == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_with_the_capability_off_there_is_no_cap(session_factory):
    user, _ = await make_user(session_factory, "budget-off@example.com")
    async with session_factory() as session:
        assert await daily_budget(session, Installation(on=False), str(user.id)) is None
        assert await daily_budget(session, None, str(user.id)) is None


def test_the_budget_text_names_spend_limit_and_share():
    assert budget_text(DailyBudget(0.42, 5.0, "2026-12-09")) == (
        "Today: $0.42 of $5.00 (8%). Resets at midnight your time."
    )
    # Never "100%" while a turn can still run.
    assert budget_text(DailyBudget(4.999, 5.0, "d")).startswith("Today: $5.00 of $5.00 (99%)")
    assert budget_text(None) == "No daily limit"


# ── the turn ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_turn_over_the_cap_calls_no_model_and_is_audited_once():
    model = Model()
    rt, audit = runtime_with(DailyBudget(5.0, 5.0, "2026-12-09"), model)
    resp = await chat(rt)
    assert resp.content == REFUSAL
    assert model.calls == 0 and resp.usage == {} and resp.unattended_stop == "daily_budget"
    rows = audit.rows("daily_budget_reached")
    assert len(rows) == 1 and audit.events() == ["daily_budget_reached"]
    assert rows[0]["arguments"] == {"spent_usd": 5.0, "limit_usd": 5.0}


@pytest.mark.asyncio
async def test_a_turn_under_the_cap_runs_as_before():
    model = Model()
    rt, audit = runtime_with(DailyBudget(1.0, 5.0, "2026-12-09"), model)
    resp = await chat(rt)
    assert resp.content == "Here you go." and model.calls == 1
    assert "daily_budget_reached" not in audit.events()


@pytest.mark.asyncio
async def test_with_the_capability_off_a_turn_runs():
    model = Model()
    rt, _ = runtime_with(None, model)
    assert (await chat(rt)).content == "Here you go." and model.calls == 1


@pytest.mark.asyncio
async def test_a_turn_resumed_over_the_cap_ends_on_a_fixed_line_with_no_model_call():
    # approve -> resumed turn parks a card -> approve ... must not keep model
    # turns running past the limit: the approved call ran (the owner said
    # yes), and the follow-up turn is one fixed line.
    model = Model()
    rt, audit = runtime_with(DailyBudget(9.0, 5.0, "2026-12-09"), model)
    resp = await chat(rt, approved_step=ApprovedStep("google_workspace.send_email", {"ok": True}))
    assert resp.content == f"Done: send an email. {STOPPED_THERE}"
    assert model.calls == 0 and resp.unattended_stop == "daily_budget"
    [row] = audit.rows("daily_budget_reached")
    assert row["arguments"] == {"spent_usd": 9.0, "limit_usd": 5.0, "approved_tool": "google_workspace.send_email"}
    failed = await chat(
        rt, approved_step=ApprovedStep("google_workspace.send_email", {"ok": False, "error": "x"})
    )
    assert failed.content == f"I tried to send an email, but it didn't work. {STOPPED_THERE}"
    assert model.calls == 0


@pytest.mark.asyncio
async def test_a_turn_resumed_under_the_cap_runs():
    model = Model()
    rt, audit = runtime_with(DailyBudget(1.0, 5.0, "2026-12-09"), model)
    resp = await chat(rt, approved_step=ApprovedStep("reminders.create", {"ok": True}))
    assert resp.content == "Here you go." and model.calls == 1
    assert "daily_budget_reached" not in audit.events()


@pytest.mark.asyncio
async def test_an_approval_over_the_cap_runs_the_call_then_stops_there(client, session_factory):
    from api.routes import agent as agent_routes
    from main import app
    from tests.conftest import auth_headers
    from tests.test_resume_after_approval import RecordingExecutor as Executor
    from tests.test_resume_after_approval import _park_action, _runtime

    model = Model()
    runtime, executor = _runtime(session_factory, model, Executor(result={"ok": True, "result": "sent"}))

    async def read(user_id: str) -> DailyBudget:
        return DailyBudget(5.0, 5.0, "2026-12-09")

    runtime.use_daily_budget(read)
    app.dependency_overrides[agent_routes.get_runtime] = lambda: runtime
    try:
        user, token = await make_user(session_factory, "budget-resume@example.com")
        conv = (await client.post("/api/agent/conversations", headers=auth_headers(token), json={})).json()
        action = await _park_action(session_factory, user, conv["id"])
        decided = await client.post(
            f"/api/agent/approvals/{action.action_id}", headers=auth_headers(token), json={"approved": True}
        )
        assert decided.status_code == 200
        messages = (
            await client.get(f"/api/agent/conversations/{conv['id']}", headers=auth_headers(token))
        ).json()["messages"]
    finally:
        app.dependency_overrides.pop(agent_routes.get_runtime, None)
    assert executor.calls == [{"tool": "google_workspace.send_email", "approved": True}]
    assert model.calls == 0
    assert [m["content"] for m in messages][-1] == f"Done: send an email. {STOPPED_THERE}"


@pytest.mark.asyncio
async def test_team_member_and_apply_turns_are_not_capped():
    model = Model()
    rt, audit = runtime_with(DailyBudget(9.0, 5.0, "2026-12-09"), model)
    member = await chat(rt, team_member=True)
    assert member.content == "Here you go." and model.calls == 1
    scripted = ScriptedProvider([ToolCall(id="t1", name="reminders.now", arguments={})])
    clock = Tool(name="reminders.now", description="d", parameters={"type": "object", "properties": {}})
    applied = await rt.chat(
        messages=[{"role": "user", "content": "go"}], tools=[clock], user_id="u-budget", scripted=scripted
    )
    assert applied.content != REFUSAL and applied.tool_calls
    assert "daily_budget_reached" not in audit.events()


@pytest.mark.asyncio
async def test_the_eighty_percent_line_is_added_once_a_day():
    rt, _ = runtime_with(DailyBudget(4.10, 5.0, "2026-12-09"))
    first = await chat(rt)
    assert first.content == f"Here you go.\n\n{WARNING}"
    second = await chat(rt)
    assert second.content == "Here you go."
    # Another person gets their own.
    other = await chat(rt, user_id="u-other")
    assert other.content.endswith(WARNING)


@pytest.mark.asyncio
async def test_no_eighty_percent_line_below_it():
    rt, _ = runtime_with(DailyBudget(1.0, 5.0, "2026-12-09"))
    assert (await chat(rt)).content == "Here you go."


# ── main.py ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_main_wires_the_cap_and_the_switch(session_factory, wired_app):  # noqa: F811
    user, _ = await make_user(session_factory, "budget-wiring@example.com")
    read = wired_app.state.agent_runtime._daily_budget
    state = await read(str(user.id))
    assert (state.spent_usd, state.limit_usd) == (0.0, 5.0)
    await wired_app.state.installation.set_capability_settings(KEY, {"daily_limit_cents": 100}, actor_id=user.id)
    assert (await read(str(user.id))).limit_usd == 1.0
    await wired_app.state.installation.set_capabilities({KEY: False}, actor_id=user.id)
    assert await read(str(user.id)) is None


# ── background runs ───────────────────────────────────────────────────────


async def _conversations(session_factory, user_id) -> list[Conversation]:
    from sqlalchemy import select

    async with session_factory() as session:
        rows = await session.execute(select(Conversation).where(Conversation.user_id == user_id))
        return list(rows.scalars().all())


def _background(user) -> Any:
    from services.automation.runner import UnattendedRequest

    return UnattendedRequest(
        user_id=str(user.id), origin="schedule:abc", label="Canvas", prompt="What is due?",
        reads=("canvas.get_upcoming",), run_id="run-1",
    )


@pytest.mark.asyncio
async def test_a_background_run_over_the_cap_is_skipped_before_it_writes_anything(session_factory):
    from tests.test_background_model import runner

    model = Model()
    rt, audit = runtime_with(DailyBudget(5.0, 5.0, "2026-12-09"), model)
    user, _ = await make_user(session_factory, "budget-background@example.com")
    outcome = await runner(session_factory, rt).run(_background(user))
    assert (outcome.status, outcome.reply, outcome.conversation_id) == ("skipped_daily_budget", SKIP, None)
    assert model.calls == 0 and await _conversations(session_factory, user.id) == []
    assert len(audit.rows("daily_budget_reached")) == 1


@pytest.mark.asyncio
async def test_a_background_run_the_runtime_refuses_after_all_is_skipped_too(session_factory):
    # The cap reached between the runner's check and the turn's own (another
    # turn finished meanwhile): the runtime's check is the backstop.
    from tests.test_background_model import runner

    model = Model()
    rt, audit = runtime_with(None, model)
    reads = iter([DailyBudget(1.0, 5.0, "d"), DailyBudget(5.0, 5.0, "d")])

    async def read(user_id: str) -> DailyBudget:
        return next(reads)

    rt.use_daily_budget(read)
    user, _ = await make_user(session_factory, "budget-background-race@example.com")
    outcome = await runner(session_factory, rt).run(_background(user))
    assert outcome.status == "skipped_daily_budget"
    assert model.calls == 0 and len(audit.rows("daily_budget_reached")) == 1


# ── /budget ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["messages", "messages/stream"])
async def test_budget_in_the_web_chat_answers_without_a_model(
    client, session_factory, monkeypatch, runtime_override, route  # noqa: F811
):
    from main import app
    from tests.conftest import auth_headers

    runtime_override(NoCallProvider())
    user, token = await make_user(session_factory, f"budget-web-{route.replace('/', '-')}@example.com")
    await spend(session_factory, user.id, 280_000, datetime.now(timezone.utc) - timedelta(seconds=5))
    monkeypatch.setattr(app.state, "installation", Installation(), raising=False)
    headers = auth_headers(token)
    conv = (await client.post("/api/agent/conversations", json={"title": "x"}, headers=headers)).json()["id"]

    resp = await client.post(f"/api/agent/conversations/{conv}/{route}", json={"content": " /budget "}, headers=headers)

    assert resp.status_code in (200, 201)
    expected = "Today: $0.42 of $5.00 (8%). Resets at midnight your time."
    assert expected in resp.text
    thread = await client.get(f"/api/agent/conversations/{conv}", headers=headers)
    assert [m["content"] for m in thread.json()["messages"]] == ["/budget", expected]


@pytest.mark.asyncio
async def test_budget_in_the_web_chat_with_the_capability_off(
    client, session_factory, monkeypatch, runtime_override  # noqa: F811
):
    from main import app
    from tests.conftest import auth_headers

    runtime_override(NoCallProvider())
    _user, token = await make_user(session_factory, "budget-web-off@example.com")
    monkeypatch.setattr(app.state, "installation", Installation(on=False), raising=False)
    headers = auth_headers(token)
    conv = (await client.post("/api/agent/conversations", json={"title": "x"}, headers=headers)).json()["id"]
    resp = await client.post(f"/api/agent/conversations/{conv}/messages", json={"content": "/budget"}, headers=headers)
    assert resp.status_code == 201, resp.text
    assert resp.json()["assistant_message"]["content"] == "No daily limit"


@pytest.mark.asyncio
async def test_budget_on_telegram_answers_the_linked_account():
    from tests.test_integration_seams import LINKED_CHAT, _telegram

    service, sent = _telegram()
    asked: list[str] = []

    async def budget(user_id: str) -> str:
        asked.append(user_id)
        return "Today: $0.42 of $5.00 (8%). Resets at midnight your time."

    service.budget = budget
    await service._handle_message(telegram_dm(LINKED_CHAT, "/budget"))
    assert asked == ["seams-user"]
    assert sent[-1] == (
        "sendMessage",
        {"chat_id": LINKED_CHAT, "text": "Today: $0.42 of $5.00 (8%). Resets at midnight your time."},
    )
    await service._client.aclose()


@pytest.mark.asyncio
async def test_budget_on_slack_answers_the_linked_account():
    from tests.test_integration_seams import DM, _dm, _slack

    channel = _slack()
    posted: list[tuple[str, str]] = []

    async def post_text(ch: str, text: str):
        posted.append((ch, text))
        return {}

    async def budget(user_id: str) -> str:
        assert user_id == channel.user_id
        return "No daily limit"

    channel._post_text = post_text  # type: ignore[method-assign]
    channel._handle_chat = lambda ch, text: posted.append(("chat", text))  # type: ignore[method-assign]
    channel.budget = budget
    await channel._on_events_api(_dm("Budget", 1))
    await channel._on_events_api(_dm("budget please", 2))
    await channel.wait_idle()
    # The keyword's reply runs off the socket loop; other text goes to the chat.
    assert sorted(posted) == [(DM, "No daily limit"), ("chat", "budget please")]
    await channel._connector.close()


@pytest.mark.asyncio
async def test_the_channels_budget_reply_reads_the_same_figure(session_factory):
    user, _ = await make_user(session_factory, "budget-reply@example.com")
    await spend(session_factory, user.id, 280_000, datetime.now(timezone.utc) - timedelta(seconds=5))
    app = SimpleNamespace(state=SimpleNamespace(installation=Installation()))
    reply = budget_mod.budget_replier(app, session_factory)
    assert await reply(str(user.id)) == "Today: $0.42 of $5.00 (8%). Resets at midnight your time."


# ── Telegram /usage counts today in the person's zone, like /budget ───────


@pytest.mark.asyncio
async def test_telegram_usage_counts_today_from_midnight_in_the_persons_zone(session_factory, monkeypatch):
    import httpx

    from models.user import User
    from services.notifications.telegram import TelegramService
    from tests.test_telegram import FakeTelegramAPI

    api = FakeTelegramAPI()
    real_client_cls = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client_cls(**{**kw, "transport": httpx.MockTransport(api.handler)})
    )
    user, _ = await make_user(session_factory, "budget-tg-usage@example.com")
    async with session_factory() as session:
        row = await session.get(User, user.id)
        row.telegram_chat_id, row.timezone = 5151, "Pacific/Kiritimati"  # UTC+14
        await session.commit()
    # Just after midnight in Kiritimati: before 14:00 local that is still
    # yesterday in UTC, which a UTC count would leave out.
    from zoneinfo import ZoneInfo

    now = datetime.now(timezone.utc)
    local_midnight = now.astimezone(ZoneInfo("Pacific/Kiritimati")).replace(hour=0, minute=0, second=0, microsecond=0)
    await spend(session_factory, user.id, 1234, min(local_midnight + timedelta(seconds=1), now))
    service = TelegramService(token="123:fake", session_factory=session_factory)
    try:
        await service._handle_message(telegram_dm(5151, "/usage"))
        text = api.sent_messages()[-1]["text"]
    finally:
        await service._client.aclose()
    assert "Since midnight your time: 1,234 tokens" in text
