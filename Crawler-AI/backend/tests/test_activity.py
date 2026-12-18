"""Tests for the live activity hub (services/activity.py) and GET
/api/activity/now: states derived in order (working, waiting for you, paused
after a stop, watching, idle), the recent list bounded, a trigger check that
finds nothing still leaving a line, unattended runs worded by origin, and no
message text, mail body or secret ever reaching an event.

Why it exists: the desktop buddy is how the owner knows Crawler is alive; a
wrong state ("idle" while a card waits) or a leaked mail body on an
always-visible window would both defeat it.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from services import activity
from services.agent import cancel
from tests.conftest import auth_headers, make_user
from tests.test_trigger_service import (
    T0,
    FakeExecutor,
    add_trigger,
    connector,
    gmail,
    mail,
    service,
    sweep,
)


@pytest.fixture(autouse=True)
def _fresh():
    activity.reset()
    yield
    activity.reset()


def test_states_come_in_order_of_what_the_owner_needs_to_know():
    watch = [{"text": 'Gmail "Dinner"', "every": "every 5 min", "next_at": None}]
    s = activity.summary("u", pending=[], watching=[])
    assert (s["state"], s["headline"]) == ("idle", activity.IDLE_HEADLINE)
    s = activity.summary("u", pending=[], watching=watch)
    assert (s["state"], s["headline"]) == ("watching", 'Watching: Gmail "Dinner" every 5 min')
    s = activity.summary("u", pending=["send an email"], watching=watch)
    assert (s["state"], s["headline"], s["pending_approvals"]) == (
        "waiting_for_you",
        "Waiting for your OK to send an email",
        1,
    )
    assert activity.summary("u", pending=["a", "b"], watching=[])["headline"] == "Waiting for your OK on 2 things"
    with activity.turn("u"):
        s = activity.summary("u", pending=["send an email"], watching=watch)
        assert (s["state"], s["headline"]) == ("working", "Answering your message")
        activity.on_event("u", {"type": "tool_call", "data": {"name": "web.search", "query": "lupa"}})
        assert activity.summary("u", pending=[], watching=[])["headline"] == "Searching the web…"
    assert activity.summary("u", pending=[], watching=[], busy=True)["state"] == "working"
    off = activity.summary("u", pending=[], watching=[], switched_off="Your triggers are switched off.")
    assert (off["state"], off["headline"]) == ("paused", "Your triggers are switched off.")
    assert activity.summary("u", pending=[], watching=[])["recent"][0]["text"] == "Answered your message"


def test_a_stop_reads_paused_for_a_while(monkeypatch):
    now = [T0]
    monkeypatch.setattr(activity, "_now", lambda: now[0])
    cancel.request_cancel("stopper")
    try:
        s = activity.summary("stopper", pending=[], watching=[])
        assert (s["state"], s["headline"]) == ("paused", activity.STOPPED_HEADLINE)
        assert s["recent"][0]["text"] == "You asked me to stop"
        now[0] = T0 + activity.STOP_SHOWS_FOR + timedelta(seconds=1)
        assert activity.summary("stopper", pending=[], watching=[])["state"] == "idle"
    finally:
        cancel.clear("stopper")


def test_the_recent_list_is_bounded_newest_first():
    for i in range(activity.RECENT_MAX + 25):
        activity.note("u", f"line {i}")
    assert len(activity._users["u"].recent) == activity.RECENT_MAX
    recent = activity.summary("u", pending=[], watching=[])["recent"]
    assert len(recent) == activity.RECENT_SHOWN
    assert recent[0]["text"] == f"line {activity.RECENT_MAX + 24}"


@pytest.mark.asyncio
async def test_runs_are_worded_by_origin_and_outcome():
    with activity.run("u", "trigger:1", "Dinner") as work:
        assert activity.summary("u", pending=[], watching=[])["headline"] == 'Trigger "Dinner" started a task'
        activity.run_done(work, "card_parked")
    with pytest.raises(RuntimeError):
        with activity.run("u", "schedule:2", "Daily briefing"):
            raise RuntimeError
    with activity.run("u", "errand:autopilot:3", "Friends") as work:
        activity.run_done(work, "ok")
    lines = [r["text"] for r in activity.summary("u", pending=[], watching=[])["recent"]]
    assert lines == [
        'Answered a message for "Friends"',
        'Answering a message for "Friends"',
        'Didn\'t finish: running "Daily briefing"',
        'Running "Daily briefing"',
        'Trigger "Dinner" is waiting for your OK',
        'Trigger "Dinner" started a task',
    ]


def test_step_lines_never_carry_arguments():
    secret = "SECRET-sk-live-123 dinner for two at Lupa"
    with activity.turn("u"):
        for name in ("google_workspace.send_email", "browser.act", "web.search", "mcp.x.y"):
            activity.on_event(
                "u",
                {"type": "tool_call", "data": {"name": name, "body": secret, "text": secret, "query": secret}},
            )
            assert "SECRET" not in str(activity.summary("u", pending=[], watching=[]))


@pytest.mark.asyncio
async def test_a_trigger_check_that_finds_nothing_still_leaves_a_line(session_factory):
    user, _ = await make_user(session_factory, "activity-quiet@example.com")
    row = await connector(session_factory, user)
    await add_trigger(session_factory, user, row, label="Dinner")
    svc = service(session_factory, FakeExecutor())
    await sweep(svc)
    lines = [r["text"] for r in activity.summary(user.id, pending=[], watching=[])["recent"]]
    assert lines == ['Checked your email for "Dinner": nothing new']


@pytest.mark.asyncio
async def test_a_trigger_that_fires_names_it_without_the_mail(session_factory):
    user, _ = await make_user(session_factory, "activity-fire@example.com")
    row = await connector(session_factory, user)
    await add_trigger(session_factory, user, row, label="Dinner")
    svc = service(session_factory, FakeExecutor(gmail(mail("m1", subject="Table for two at Lupa"))))
    await sweep(svc)
    recent = activity.summary(user.id, pending=[], watching=[])["recent"]
    assert [r["text"] for r in recent] == ['Trigger "Dinner" fired', 'Found 1 new for "Dinner"']
    assert "Lupa" not in str(recent) and "SECRET" not in str(recent) and "smith" not in str(recent)


@pytest.mark.asyncio
async def test_a_failed_check_says_why_in_plain_words(session_factory):
    user, _ = await make_user(session_factory, "activity-fail@example.com")
    row = await connector(session_factory, user, active=False)
    await add_trigger(session_factory, user, row, label="Dinner")
    await sweep(service(session_factory, FakeExecutor()))
    [line] = activity.summary(user.id, pending=[], watching=[])["recent"]
    assert line["text"].startswith('Couldn\'t check "Dinner": The account this trigger checks')


class _Installation:
    def __init__(self, keys):
        self.keys = frozenset(keys)

    async def enabled_keys(self):
        return self.keys


class _Card:
    tool_name = "google_workspace.send_email"
    arguments = {"body": "SECRET BODY", "to": "alex@example.com"}


class _Runtime:
    def __init__(self, cards):
        self.cards = cards

    async def list_pending_approvals(self, user_id):
        return self.cards.get(user_id, [])


@pytest.fixture
def app_state():
    """app.state's runtime and installation, put back after the test."""
    from main import app

    saved = dict(app.state._state)
    yield app.state
    app.state._state.clear()
    app.state._state.update(saved)


@pytest.mark.asyncio
async def test_the_endpoint_answers_for_the_caller_only(client, session_factory, app_state):

    owner, token = await make_user(session_factory, "activity-owner@example.com")
    other, other_token = await make_user(session_factory, "activity-other@example.com")
    row = await connector(session_factory, owner)
    trigger_id = await add_trigger(session_factory, owner, row, label="Dinner", interval_minutes=5)
    app_state.installation = _Installation({"event_triggers"})
    app_state.agent_runtime = _Runtime({str(owner.id): [_Card()]})
    activity.note(owner.id, "Checked your email for \"Dinner\": nothing new")

    body = (await client.get("/api/activity/now", headers=auth_headers(token))).json()
    assert body["state"] == "waiting_for_you"
    assert body["headline"] == "Waiting for your OK to send an email"
    assert body["watching"] == [
        {
            "text": 'Gmail "Dinner"',
            "every": "every 5 min",
            "next_at": body["watching"][0]["next_at"],
            "trigger_id": str(trigger_id),
            "checked": "not checked yet",
            "last_fired": None,
        }
    ]
    assert body["action"] is None
    assert body["watching"][0]["next_at"].startswith(T0.date().isoformat())
    assert body["recent"][0]["text"] == 'Checked your email for "Dinner": nothing new'
    assert "SECRET" not in str(body) and "alex@" not in str(body)

    theirs = (await client.get("/api/activity/now", headers=auth_headers(other_token))).json()
    assert theirs == {
        "state": "idle",
        "headline": "Not watching anything",
        "pending_approvals": 0,
        "watching": [],
        "recent": [],
        "action": {"label": "Watch my email", "href": "/connectors?watch=email"},
    }

    # The switch off: the trigger is not watched, and the buddy says why.
    app_state.installation = _Installation(set())
    app_state.agent_runtime = _Runtime({})
    off = (await client.get("/api/activity/now", headers=auth_headers(token))).json()
    assert off["state"] == "paused" and off["watching"] == [] and "switched off" in off["headline"]


def test_intervals_read_as_words():
    from api.routes.activity import every

    assert [every(m) for m in (5, 60, 90, 120, 1440, 2880)] == [
        "every 5 min",
        "every hour",
        "every 90 min",
        "every 2 hours",
        "every day",
        "every 2 days",
    ]


@pytest.mark.asyncio
async def test_each_watch_says_when_it_was_checked_and_last_fired(client, session_factory, app_state, monkeypatch):
    monkeypatch.setattr(activity, "_now", lambda: T0)
    owner, token = await make_user(session_factory, "activity-heartbeat@example.com")
    row = await connector(session_factory, owner)
    await add_trigger(
        session_factory,
        owner,
        row,
        label="Do what my emails ask",
        interval_minutes=1,
        last_checked_at=T0 - timedelta(seconds=40),
        last_fired_at=T0 - timedelta(minutes=3),
    )
    app_state.installation = _Installation({"event_triggers"})
    app_state.agent_runtime = _Runtime({})
    body = (await client.get("/api/activity/now", headers=auth_headers(token))).json()
    [watch] = body["watching"]
    assert (watch["checked"], watch["last_fired"]) == ("checked 40 s ago", "last fired 3 min ago")
    assert body["state"] == "watching"
    assert body["headline"] == 'Watching: Gmail "Do what my emails ask" · checked 40 s ago'


def test_ago_reads_short():
    assert activity.ago(None) == ""
    now = activity._now()
    assert [activity.ago(now - timedelta(seconds=s)) for s in (5, 125, 7300, 200000)] == [
        "5 s ago",
        "2 min ago",
        "2 h ago",
        "2 d ago",
    ]
