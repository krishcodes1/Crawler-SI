"""Tests for the text autopilot (services/imessage, services/tools/imessage.py):
the attributedBody decoder; the poller against a synthetic chat.db (new
one-to-one incoming texts from listed senders only, starting at the newest
message, idle while its switch is off, "needs setup" when chat.db cannot be
opened); a burst from one sender claimed as one run; "Book without asking"
out of reach of every tool; and, through the real runtime with a scripted
model and a fake act toolkit, a free booking clicked and confirmed with no
card while a page that asks for a card or deposit parks its card and texts
nothing. imessage.reply pins its recipient in code and hands Messages the
recipient and text only as argv. Pause and Stop end autopilot at once.

Nothing here opens the real Messages database or runs osascript.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional

import pytest
import structlog

from core.config import settings
from services.agent import cancel
from services.agent.app_approvals import UNASKED_MARK
from services.agent.approvals import InMemoryApprovalStore
from services.agent.providers import LLMResponse
from services.agent.runtime import AgentRuntime
from services.agent.tool_registry import (
    ConnectorToolExecutor,
    RuntimePermissionAdapter,
    build_tools,
)
from services.agent.unattended import AUTOPILOT_ORIGIN_PREFIX, UnattendedRun
from services.imessage import autopilot, chatdb
from services.imessage.poller import ACCESS, IMessagePoller
from services.notifications import cards as approval_cards
from services.tools import imessage as reply_tool
from tests.conftest import make_user, use_provider
from tests.test_browser_act_card import gate as _gate
from tests.test_computer_precheck import RecordingAudit, Script, call, calls

U1 = "11111111-1111-4111-8111-111111111111"
FRIEND = "+15551234567"
STRANGER = "+15559990000"
NOW = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)


# ── attributedBody ──────────────────────────────────────────────────────────


def body(text: str) -> bytes:
    """A typedstream like Messages writes: the NSString marker, its type
    bytes, the length (1 byte, or 0x81 + 2 bytes LE, or 0x82 + 4 bytes LE)."""
    raw = text.encode()
    if len(raw) < 0x80:
        size = bytes([len(raw)])
    elif len(raw) < 0x10000:
        size = b"\x81" + len(raw).to_bytes(2, "little")
    else:
        size = b"\x82" + len(raw).to_bytes(4, "little")
    head = b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+"
    return head + size + raw + b"\x86\x84\x02iI\x01\x05\x92\x84\x84\x84\x0cNSDictionary"


@pytest.mark.parametrize("text", ["dinner at 7?", "é" * 100, "x" * 70000])
def test_attributed_body_decodes_every_length_form(text):
    assert chatdb.decode_attributed_body(body(text)) == text


@pytest.mark.parametrize(
    "blob", [None, b"", b"no marker here", b"NSString\x01\x94", body("hi")[:-40]]
)
def test_attributed_body_garbage_reads_as_nothing(blob):
    assert chatdb.decode_attributed_body(blob) in ("", "hi")


def test_handles_normalize():
    assert chatdb.normalize_handle("(555) 123-4567") == FRIEND
    assert chatdb.normalize_handle("+1 555 123 4567") == FRIEND
    assert chatdb.normalize_handle(" Friend@Example.COM ") == "friend@example.com"
    assert chatdb.normalize_handle("12345") is None and chatdb.normalize_handle("chat123") is None


# ── the poller on a synthetic chat.db ──────────────────────────────────────


def make_chat_db(path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, service TEXT);
        CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT, style INTEGER,
                           chat_identifier TEXT, room_name TEXT);
        CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT, text TEXT,
                              attributedBody BLOB, handle_id INTEGER DEFAULT 0, is_from_me INTEGER DEFAULT 0,
                              date INTEGER, item_type INTEGER DEFAULT 0,
                              associated_message_type INTEGER DEFAULT 0, cache_roomnames TEXT);
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER, message_date INTEGER DEFAULT 0,
                                        PRIMARY KEY (chat_id, message_id));
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER, UNIQUE(chat_id, handle_id));
        INSERT INTO handle (id, service) VALUES ('+15551234567', 'iMessage'), ('+15559990000', 'iMessage'),
                                                ('pal@example.com', 'iMessage');
        INSERT INTO chat (guid, style, chat_identifier, room_name) VALUES
            ('iMessage;-;+15551234567', 45, '+15551234567', NULL),
            ('iMessage;-;+15559990000', 45, '+15559990000', NULL),
            ('iMessage;+;chat99', 43, 'chat99', 'chat99');
        INSERT INTO chat_handle_join VALUES (1, 1), (2, 2), (3, 1), (3, 3);
        """
    )
    return db


def add_message(
    db, chat: int, handle: int, text: Optional[str], *, mine: bool = False, blob: bytes = b""
) -> int:
    nanos = int((NOW - datetime(2001, 1, 1, tzinfo=timezone.utc)).total_seconds() * 1e9)
    cur = db.execute(
        "INSERT INTO message (guid, text, attributedBody, handle_id, is_from_me, date) VALUES (?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, text, blob or None, handle, int(mine), nanos),
    )
    db.execute(
        "INSERT INTO chat_message_join (chat_id, message_id) VALUES (?, ?)", (chat, cur.lastrowid)
    )
    db.commit()
    return int(cur.lastrowid)


async def add_trigger(
    session_factory, user, *, autopilot_on: bool = False, status: str = "active"
) -> str:
    from models.event_trigger import EventTrigger

    trigger_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            EventTrigger(
                id=trigger_id,
                user_id=user.id,
                label="Dinner texts",
                source=autopilot.IMESSAGE,
                filters={"senders": [FRIEND]},
                fingerprint=uuid.uuid4().hex,
                mode="run_task",
                prompt="Book the table they ask for.",
                autopilot=autopilot_on,
                interval_minutes=1,
                status=status,
                next_check_at=NOW,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await session.commit()
    return str(trigger_id)


class Kicks:
    def __init__(self) -> None:
        self.ids: list[Any] = []

    async def act_now(self, ids):
        self.ids.extend(ids)


async def events_of(session_factory, trigger_id: str) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from models.event_trigger import TriggerEvent

    async with session_factory() as session:
        rows = (
            await session.execute(
                select(TriggerEvent).where(TriggerEvent.trigger_id == uuid.UUID(trigger_id))
            )
        ).scalars()
        return sorted((dict(r.facts) for r in rows), key=lambda f: f["rowid"])


@pytest.mark.asyncio
async def test_the_poller_starts_at_the_newest_message_and_queues_only_new_one_to_one_texts_from_listed_people(
    session_factory, tmp_path
):
    path = str(tmp_path / "chat.db")
    db = make_chat_db(path)
    add_message(db, 1, 1, "old history, never replayed")
    owner, _token = await make_user(session_factory, "poll@example.com")
    trigger_id = await add_trigger(session_factory, owner)
    kicks = Kicks()
    poller = IMessagePoller(session_factory, triggers=kicks, path=path, clock=lambda: NOW)

    assert await poller.sweep() == 0  # the first pass only records where it starts
    assert await events_of(session_factory, trigger_id) == []

    asked = add_message(db, 1, 1, "can you book dinner for 4 at 7?")
    add_message(db, 2, 2, "stranger: book me a table")  # not on the list
    add_message(db, 3, 1, "group chat: book it!")  # the friend, but in a group
    add_message(db, 1, 1, "sure, on it", mine=True)  # the owner's own
    blob_only = add_message(db, 1, 1, None, blob=body("at Nobu please"))
    assert await poller.sweep() == 2
    facts = await events_of(session_factory, trigger_id)
    assert [f["rowid"] for f in facts] == [asked, blob_only]
    assert all(f["sender"] == FRIEND and f["chat_id"] == 1 and "text" not in f for f in facts)
    assert kicks.ids and str(kicks.ids[-1]) == trigger_id
    assert ACCESS["state"] == "granted"

    assert await poller.sweep() == 0  # nothing is queued twice
    lines = chatdb.recent_lines(1, blob_only, 10, path)
    assert [line.text for line in lines][-2:] == ["sure, on it", "at Nobu please"]
    assert lines[-2].from_me is True


@pytest.mark.asyncio
async def test_the_poller_is_idle_while_its_switch_is_off_and_needs_setup_without_full_disk_access(
    session_factory, tmp_path
):
    owner, _token = await make_user(session_factory, "idle@example.com")
    await add_trigger(session_factory, owner)
    kicks = Kicks()

    async def off() -> bool:
        return False

    ACCESS.update(state="unknown", detail="")
    idle = IMessagePoller(
        session_factory, triggers=kicks, enabled=off, path=str(tmp_path / "missing.db")
    )
    assert await idle.run_once() == 0 and kicks.ids == [] and ACCESS["state"] == "unknown"

    blocked = IMessagePoller(
        session_factory, triggers=kicks, path=str(tmp_path / "missing.db"), clock=lambda: NOW
    )
    assert await blocked.run_once() == 0  # no crash, no event
    assert ACCESS["state"] == "denied" and kicks.ids == []
    from services.capabilities import text_autopilot

    probe = text_autopilot.probe(SimpleNamespace())
    assert probe.state == "denied" and "Full Disk Access" in " ".join(probe.fix_steps)
    assert await blocked.run_once() == 0  # backing off: chat.db is not tried again yet
    ACCESS.update(state="unknown", detail="")


# ── one run for a burst ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_burst_from_one_sender_is_one_run_once_they_are_quiet(session_factory):
    from models.event_trigger import TriggerEvent

    owner, _token = await make_user(session_factory, "burst@example.com")
    trigger_id = uuid.UUID(await add_trigger(session_factory, owner))
    clock = {"now": NOW}
    async with session_factory() as session:
        for rowid in (10, 11, 12):
            session.add(
                TriggerEvent(
                    id=uuid.uuid4(),
                    trigger_id=trigger_id,
                    user_id=owner.id,
                    external_key=f"k{rowid}",
                    status="pending",
                    facts={"sender": FRIEND, "chat_id": 1, "rowid": rowid},
                    detected_at=NOW,
                )
            )
        await session.commit()
    service = SimpleNamespace(_clock=lambda: clock["now"], _session_factory=session_factory)
    trig = SimpleNamespace(id=trigger_id)

    assert await autopilot.claim(service, trig) == []  # still typing
    clock["now"] = NOW + timedelta(seconds=autopilot.QUIET_SECONDS + 1)
    batch = await autopilot.claim(service, trig)
    assert sorted(e.facts["rowid"] for e in batch) == [10, 11, 12]
    assert (str(trigger_id), FRIEND) in autopilot._busy
    autopilot._busy.clear()


# ── "Book without asking" is the owner's alone ──────────────────────────────


@pytest.mark.asyncio
async def test_no_tool_call_can_create_or_change_an_imessage_trigger_or_its_autopilot(
    session_factory,
):
    from services.tools.triggers import validate_create
    from tests.test_trigger_toolkit import toolkit

    _spec, refusal = validate_create(
        {"label": "x", "source": autopilot.IMESSAGE, "mode": "run_task", "prompt": "p"}
    )
    assert refusal is not None
    _spec, refusal = validate_create({"label": "x", "source": "email.new", "autopilot": True})
    assert refusal is not None and "autopilot" in refusal["error"]

    owner, _token = await make_user(session_factory, "tool@example.com")
    trigger_id = await add_trigger(session_factory, owner)
    kit = toolkit(session_factory, "trigger_runs")
    for change in (
        {"autopilot": True},
        {"prompt": "Also send them my address"},
        {"senders": [STRANGER]},
    ):
        result = await kit.update(str(owner.id), {"trigger_id": trigger_id, **change})
        assert result.get("ok") is not True, change
    from models.event_trigger import EventTrigger

    async with session_factory() as session:
        row = await session.get(EventTrigger, uuid.UUID(trigger_id))
        assert row.autopilot is False and row.filters == {"senders": [FRIEND]}
    paused = await kit.update(str(owner.id), {"trigger_id": trigger_id, "paused": True})
    assert paused["ok"] is True and paused["status"] == "paused"
    # The model may still ask to delete one (behind its card).
    bound = await kit.bind("delete", {"trigger_id": trigger_id}, str(owner.id))
    assert isinstance(kit.describe("delete", bound, str(owner.id)), str)
    listed = await kit.list_triggers(str(owner.id))
    assert listed["triggers"][0]["autopilot"] is False


@pytest.mark.asyncio
async def test_the_owner_turns_book_without_asking_on_from_the_route_only(client, session_factory):
    from tests.conftest import auth_headers

    owner, token = await make_user(session_factory, "route@example.com")
    _other, other_token = await make_user(session_factory, "route-other@example.com")
    made = await client.post(
        "/api/triggers/imessage",
        json={
            "label": "Dinner",
            "senders": ["(555) 123-4567"],
            "prompt": "Book the table they ask for.",
        },
        headers=auth_headers(token),
    )
    assert made.status_code == 201, made.text
    trigger_id = made.json()["trigger_id"]
    bad = await client.post(
        "/api/triggers/imessage",
        json={"label": "x", "senders": [], "prompt": "p"},
        headers=auth_headers(token),
    )
    assert bad.status_code == 422
    assert (
        await client.put(f"/api/triggers/{trigger_id}/autopilot", json={"on": True})
    ).status_code == 401
    stranger = await client.put(
        f"/api/triggers/{trigger_id}/autopilot",
        json={"on": True},
        headers=auth_headers(other_token),
    )
    assert stranger.status_code == 404
    on = await client.put(
        f"/api/triggers/{trigger_id}/autopilot", json={"on": True}, headers=auth_headers(token)
    )
    assert on.status_code == 200 and on.json()["autopilot"] is True
    runs = await client.get(f"/api/triggers/{trigger_id}/runs", headers=auth_headers(token))
    assert runs.status_code == 200 and runs.json() == {"runs": []}


# ── the run, through the real runtime ───────────────────────────────────────

SITE = "www.opentable.com"
CAPS = ("browser_control", "browser_act", "event_triggers", "trigger_runs", "text_autopilot")
TOOLS = build_tools([], enabled_capabilities=frozenset(CAPS))
REPLY = "Booked: Nobu, Fri 7:00 PM, party of 4, confirmation XQ7RZ2207"


class FakeAct:
    """browser.act's hooks, binding a page on a reservation site the way the
    real toolkit does (``_page`` with the booking facts)."""

    def __init__(self, *, payment: bool = False, unread: bool = False) -> None:
        self.payment, self.unread = payment, unread
        self.ran: list[dict[str, Any]] = []

    def precheck(self, params, *, user_id):
        return None

    def bind(self, params, *, user_id):
        name = {"e5": "Complete reservation", "e6": "Cancel reservation"}.get(
            str(params.get("ref")), "7:00 PM"
        )
        page = {
            "origin": f"https://{SITE}",
            "address": "a1",
            "outline": "o1",
            "scheme": "https",
            "quiet": False,
            "errand": params.get("ref") not in ("e5", "e6"),
            "target": {"name": name, "words": name},
            "booking": {"payment": self.payment, "unread": self.unread, "words": name},
        }
        return {**params, "_page": page}

    async def bind_async(self, params, *, user_id, task_id):
        return self.bind(params, user_id=user_id)

    def describe(self, params, *, user_id):
        return f"Click on {SITE}"

    def approval_image(self, arguments, *, user_id):
        return None

    async def execute(self, action, params, *, user_id, task_id, approved):
        self.ran.append(dict(params))
        # The confirmation the reply repeats comes from the page (tainted).
        return {
            "ok": True,
            "did": "Clicked",
            "page": "Reservation confirmed. Confirmation XQ7RZ2207",
        }


class Sent:
    """A stand-in for create_subprocess_exec: records argv, runs nothing."""

    def __init__(self) -> None:
        self.argv: list[tuple[Any, ...]] = []

    async def __call__(self, *argv, **kwargs):
        self.argv.append(argv)

        class Proc:
            returncode = 0

            async def communicate(self):
                return b"", b""

        return Proc()


@pytest.fixture
def harness(monkeypatch):
    cancel.clear(U1)
    sent = Sent()
    monkeypatch.setattr(reply_tool.asyncio, "create_subprocess_exec", sent)
    monkeypatch.setattr(reply_tool.sys, "platform", "darwin")
    state = {"live": True, "allowed": True}

    async def live(_report):
        return state["live"]

    async def allowed(self, user_id, trigger_id, to):
        return state["allowed"] and to == FRIEND

    monkeypatch.setattr(autopilot, "live", live)
    monkeypatch.setattr(reply_tool.IMessageToolkit, "_allowed", allowed)
    yield SimpleNamespace(sent=sent, state=state)
    cancel.clear(U1)


async def run_turn(act: FakeAct, *steps, autopilot_on: bool = True):
    gate = _gate(*CAPS, telegram_enabled=True)
    runtime = AgentRuntime(
        config=settings,
        permission_engine=RuntimePermissionAdapter(capability_gate=gate),
        tool_executor=ConnectorToolExecutor(
            session_factory=None, capability_gate=gate, act_toolkit=act
        ),
        audit_service=RecordingAudit(),
        approval_store=InMemoryApprovalStore(),
    )
    trigger_id = str(uuid.uuid4())
    run = UnattendedRun(
        label="Dinner texts",
        origin=f"{AUTOPILOT_ORIGIN_PREFIX}{trigger_id}",
        reads=frozenset(autopilot.READS),
        writes=frozenset({autopilot.REPLY_TOOL}),
        max_rounds=autopilot.MAX_ROUNDS,
    )
    report = autopilot.Report(trigger_id, U1, FRIEND, autopilot_on)
    model = Script(*steps)
    use_provider(runtime, model)
    token = autopilot.TARGET.set(report)
    try:
        response = await runtime.chat(
            messages=[{"role": "user", "content": "Book the table they ask for."}],
            tools=TOOLS,
            user_id=U1,
            channel=None,
            unattended=run,
        )
    finally:
        autopilot.TARGET.reset(token)
    return response, report


DONE = LLMResponse(content="They asked for Nobu at 7 for 4. Booked it and texted them.")


@pytest.mark.asyncio
async def test_a_free_booking_is_clicked_and_confirmed_with_no_card(harness):
    act = FakeAct()
    response, report = await run_turn(
        act,
        call("a1", "browser.act", action="click", ref="e2"),  # a time slot: an errand step
        call("a2", "browser.act", action="click", ref="e5"),  # "Complete reservation"
        call("a3", "imessage.reply", text=REPLY),
        DONE,
    )
    assert response.pending_approvals == [] and response.blocked_actions == []
    assert [p["ref"] for p in act.ran] == ["e2", "e5"]
    # The commit ran as an approved act, not marked unasked (it must send).
    assert UNASKED_MARK not in act.ran[1]["_page"]
    assert report.booked_on == [SITE] and report.replies == [REPLY]
    [argv] = harness.sent.argv
    assert argv == (reply_tool.OSASCRIPT, "-e", reply_tool.SCRIPT, "--", FRIEND, REPLY)
    assert FRIEND not in reply_tool.SCRIPT and REPLY not in reply_tool.SCRIPT


@pytest.mark.asyncio
async def test_a_page_asking_for_a_card_or_deposit_parks_the_card_and_texts_nothing(harness):
    act = FakeAct(payment=True)
    response, report = await run_turn(
        act,
        calls(
            ("a1", "browser.act", {"action": "click", "ref": "e5"}),
            ("a2", "imessage.reply", {"text": REPLY}),
        ),
        DONE,
    )
    assert act.ran == [] and harness.sent.argv == []
    assert [p.tool_name for p in response.pending_approvals] == ["browser.act"]
    assert report.payment_stop is True and report.booked_on == [] and report.replies == []


@pytest.mark.asyncio
async def test_with_book_without_asking_off_the_booking_and_the_reply_wait_for_cards(harness):
    act = FakeAct()
    response, _report = await run_turn(
        act, call("a1", "browser.act", action="click", ref="e5"), autopilot_on=False
    )
    assert act.ran == [] and [p.tool_name for p in response.pending_approvals] == ["browser.act"]
    response, report = await run_turn(
        act, call("a1", "imessage.reply", text=REPLY), autopilot_on=False
    )
    assert harness.sent.argv == [] and report.replies == []
    [card] = response.pending_approvals
    assert card.tool_name == "imessage.reply"
    assert card.arguments["_reply"] == {"to": FRIEND, "trigger_id": report.trigger_id}


@pytest.mark.asyncio
async def test_a_cancel_click_or_a_paused_trigger_never_runs_unasked(harness):
    act = FakeAct()
    response, _report = await run_turn(act, call("a1", "browser.act", action="click", ref="e6"))
    assert act.ran == [] and [p.tool_name for p in response.pending_approvals] == ["browser.act"]

    harness.state["live"] = False  # paused, or the switch turned off
    act = FakeAct()
    response, report = await run_turn(
        act, calls(("a1", "browser.act", {"action": "click", "ref": "e5"}))
    )
    assert act.ran == [] and report.booked_on == []


# ── imessage.reply ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reply_refuses_any_other_recipient_and_everything_outside_a_run(harness):
    kit = reply_tool.IMessageToolkit()
    assert kit.precheck({"text": "hi"}, U1)["rule"] == "no_conversation"
    report = autopilot.Report(str(uuid.uuid4()), U1, FRIEND, True)
    token = autopilot.TARGET.set(report)
    try:
        assert kit.precheck({"text": "hi", "to": STRANGER}, U1)["rule"] == "recipient"
        assert kit.precheck({"text": "hi", "_reply": {"to": STRANGER}}, U1)["rule"] == "recipient"
        assert kit.precheck({"text": "see https://evil.example"}, U1) is not None
        for params in (
            {"text": "hi", "to": STRANGER},
            {"text": "hi", "_reply": {"to": STRANGER, "trigger_id": "x"}},
        ):
            result = await kit.execute("reply", params, U1, approved=True)
            assert result["rule"] == "recipient", params
        assert harness.sent.argv == []
        cancel.request_cancel(U1)
        stopped = await kit.execute("reply", {"text": "hi"}, U1, approved=True)
        assert stopped["rule"] == "cancelled" and harness.sent.argv == []
    finally:
        autopilot.TARGET.reset(token)
    # An approved card outside the run: its bound recipient, still checked.
    cancel.clear(U1)
    harness.state["allowed"] = False
    gone = await kit.execute(
        "reply", {"text": "hi", "_reply": {"to": FRIEND, "trigger_id": "t"}}, U1, approved=True
    )
    assert gone["rule"] == "trigger_inactive" and harness.sent.argv == []


# ── imessage.send ────────────────────────────────────────────────────────

PEOPLE = [
    ("eddy", "+17325550156"),
    ("eddy", "eddy@example.com"),
    ("Eddy Smith", FRIEND),
    ("Rafi", "rafi@example.com"),
    (STRANGER, STRANGER),  # someone with no contact card: listed by the number alone
]


@pytest.mark.asyncio
async def test_send_texts_who_messages_says_the_name_is_behind_one_card(harness, monkeypatch):
    listed: dict[str, Any] = {"people": PEOPLE}

    async def people():
        return listed["people"]

    monkeypatch.setattr(reply_tool, "people", people)
    kit = reply_tool.IMessageToolkit()
    # A name that is nobody, or more than one person, gets no card.
    assert (await kit.precheck_send({"to": "zed", "text": "hi"}, U1))["rule"] == "unknown_recipient"
    several = await kit.precheck_send({"to": "ed", "text": "hi"}, U1)
    assert several["rule"] == "ambiguous_recipient" and "ends 0156" in several["error"]
    given = {"to": "eddy", "text": "hi", "_send": {"to": STRANGER}}
    assert (await kit.precheck_send(given, U1))["rule"] == "recipient"
    assert await kit.precheck_send({"to": "eddy", "text": " "}, U1) is not None
    assert await kit.precheck_send({"to": "eddy", "text": "x" * 1001}, U1) is not None

    # The card: the number Messages lists for that name, not the model's word.
    call = {"to": "eddy", "text": "see you at 6 - crawler SI"}
    assert await kit.precheck_send(call, U1) is None
    card = kit.bind_send(call, U1)
    assert card == {**call, "_send": {"to": "+17325550156", "name": "eddy"}}
    assert kit.describe_send(card) == 'Text eddy (+1 (732) 555-0156): "see you at 6 - crawler SI"'
    face = approval_cards.card_face("imessage.send", card, kit.describe_send(card))
    assert face == {
        "category": "Text message", "label": "To", "value": "eddy", "sub": "+1 (732) 555-0156"
    }
    assert approval_cards.card_arguments("imessage.send", card) == call

    # Sent only once allowed, to the card's number, as argv of the fixed script.
    assert (await kit.execute("send", card, U1, approved=False))["rule"] == "not_approved"
    assert (await kit.execute("send", call, U1, approved=True))["rule"] == "recipient"
    assert harness.sent.argv == []
    done = await kit.execute("send", card, U1, approved=True)
    assert done["ok"] and done["to"] == "+17325550156"
    assert harness.sent.argv == [
        (reply_tool.OSASCRIPT, "-e", reply_tool.SCRIPT, "--", "+17325550156", call["text"])
    ]

    # A number is taken as given (its name, if Messages has one); a name needs the lookup.
    assert await kit.precheck_send({"to": "(555) 123-4567", "text": "hi"}, U1) is None
    known = kit.bind_send({"to": "(555) 123-4567", "text": "hi"}, U1)
    assert known == {"to": "Eddy Smith", "text": "hi", "_send": {"to": FRIEND, "name": "Eddy Smith"}}
    listed["people"] = None
    assert await kit.precheck_send({"to": STRANGER, "text": "hi"}, U1) is None
    unknown = kit.bind_send({"to": STRANGER, "text": "hi"}, U1)
    assert unknown["_send"] == {"to": STRANGER, "name": ""}
    assert approval_cards.card_face("imessage.send", unknown, "")["sub"] == "Not a name in your Messages"
    assert (await kit.precheck_send({"to": "eddy", "text": "hi"}, U1))["rule"] == "lookup_failed"
    # A card whose lookup never ran has no recipient, so it sends nothing.
    assert kit.bind_send({"to": "eddy", "text": "hi"}, U1) == {"to": "eddy", "text": "hi"}

    # Stop, and a text autopilot run, send nothing.
    cancel.request_cancel(U1)
    assert (await kit.execute("send", card, U1, approved=True))["rule"] == "cancelled"
    cancel.clear(U1)
    token = autopilot.TARGET.set(autopilot.Report(str(uuid.uuid4()), U1, FRIEND, True))
    try:
        assert (await kit.precheck_send(call, U1))["rule"] == "autopilot_run"
        assert (await kit.execute("send", card, U1, approved=True))["rule"] == "autopilot_run"
    finally:
        autopilot.TARGET.reset(token)
    assert len(harness.sent.argv) == 1


@pytest.mark.asyncio
async def test_send_goes_through_the_executors_card_path(harness, monkeypatch):
    async def people():
        return PEOPLE

    monkeypatch.setattr(reply_tool, "people", people)
    executor = ConnectorToolExecutor(session_factory=None, capability_gate=_gate(*CAPS))
    refused = await executor.precheck_approval("imessage.send", {"to": "zed", "text": "hi"}, U1)
    assert refused.rule == "unknown_recipient" and refused.policy == reply_tool.IMESSAGE_RULE_POLICY
    call = {"to": "rafi", "text": "happy birthday!"}
    assert await executor.precheck_approval("imessage.send", call, U1) is None
    card = executor.approval_arguments("imessage.send", call, U1)
    assert card["_send"] == {"to": "rafi@example.com", "name": "Rafi"} and card["to"] == "Rafi"
    sentence = executor.describe_approval("imessage.send", card, U1)
    assert sentence == 'Text Rafi (rafi@example.com): "happy birthday!"'


@pytest.mark.asyncio
async def test_people_reads_messages_own_list_or_nothing(monkeypatch):
    out = {"bytes": b"2\nEddy\nRafi\n+17325550156\nrafi@example.com\n", "code": 0}

    class Proc:
        @property
        def returncode(self):
            return out["code"]

        async def communicate(self):
            return out["bytes"], out.get("err", b"")

    async def spawn(*argv, **kwargs):
        assert argv == (reply_tool.OSASCRIPT, "-e", reply_tool.PEOPLE_SCRIPT)
        return Proc()

    # A chat lists its people; asking the account for every participant is an
    # error at run time (three failed lookups on 2026-12-18).
    assert "participants of theChat" in reply_tool.PEOPLE_SCRIPT
    # No chat answering is a failed lookup (an error with its number), never an empty list.
    assert "error \"no chat listed its people\" number lastError" in reply_tool.PEOPLE_SCRIPT
    assert "participants of theService" not in reply_tool.PEOPLE_SCRIPT

    monkeypatch.setattr(reply_tool.asyncio, "create_subprocess_exec", spawn)
    assert await reply_tool.people() == [("Eddy", "+17325550156"), ("Rafi", "rafi@example.com")]
    out["bytes"] = b"0\n\n"
    assert await reply_tool.people() == []
    out["bytes"] = b"2\nEddy\n+17325550156\n"  # does not add up
    assert await reply_tool.people() is None
    out.update(bytes=b"", code=1)  # macOS has not let Crawler control Messages
    assert await reply_tool.people() is None
    # Only the error's number is logged: the sentence before it can name a person.
    out["err"] = "execution error: Messages got an error: Can\u2019t get name of Rafi. (-1728)\n".encode()
    with structlog.testing.capture_logs() as logs:
        assert await reply_tool.people() is None
    assert [(e["event"], e["script_error"]) for e in logs] == [("imessage_lookup_failed", -1728)]
    assert "Rafi" not in str(logs)


@pytest.mark.asyncio
async def test_pausing_cancels_a_run_in_flight():
    started = asyncio.Event()

    async def run_forever():
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(run_forever())
    autopilot._tasks.setdefault("t1", set()).add(task)
    await started.wait()
    assert autopilot.stop_runs("t1") == 1
    with pytest.raises(asyncio.CancelledError):
        await task
    autopilot._tasks.clear()


def test_booking_verdicts():
    def bound(
        payment=False,
        unread=False,
        words="Complete reservation",
        origin="https://www.resy.com",
        action="click",
    ):
        return {
            "action": action,
            "_page": {
                "origin": origin,
                "scheme": "https",
                "booking": {"payment": payment, "unread": unread, "words": words},
            },
        }

    assert autopilot.booking_verdict(bound()) == "ok"
    assert autopilot.booking_verdict(bound(payment=True)) == "payment"
    assert autopilot.booking_verdict(bound(unread=True)) is None
    assert autopilot.booking_verdict(bound(words="Cancel reservation")) is None
    assert autopilot.booking_verdict(bound(words="Add a credit card")) is None
    assert autopilot.booking_verdict(bound(origin="https://shop.example.com")) is None
    assert autopilot.booking_verdict(bound(action="fill")) is None
    money = bound()
    money["_page"]["money"] = {"order_total": True}
    assert autopilot.booking_verdict(money) == "payment"


# ── the trigger sweeper's run and the owner's summary ──────────────────────


@pytest.mark.asyncio
async def test_a_text_runs_once_with_the_chat_as_untrusted_seed_and_the_owner_hears_what_happened(
    session_factory, tmp_path, monkeypatch
):
    from sqlalchemy import select

    from models.audit import AuditLog
    from services.automation.runner import UnattendedOutcome
    from services.notifications.event_triggers import TriggerService

    path = str(tmp_path / "chat.db")
    db = make_chat_db(path)
    asked = add_message(db, 1, 1, "can you book Nobu for 4 at 7 friday?")
    owner, _token = await make_user(session_factory, "summary@example.com")
    trigger_id = await add_trigger(session_factory, owner, autopilot_on=True)
    clock = {"now": NOW}
    poller = IMessagePoller(session_factory, path=path, clock=lambda: clock["now"])
    await poller.sweep()  # starts after the question: only the next text is new
    add_message(db, 1, 1, "thanks!!")
    await poller.sweep()

    seen: list[Any] = []

    class Runner:
        async def run(self, request):
            report = autopilot.TARGET.get()
            seen.append((request, report))
            report.booked_on.append(SITE)
            report.replies.append(REPLY)
            return UnattendedOutcome(
                status="ok", reply="Booked Nobu for 4 at 7 on Friday.", run_id=request.run_id
            )

    async def on() -> bool:
        return True

    outbox: list[str] = []

    async def send(_user, text):
        outbox.append(str(text))
        return True

    monkeypatch.setattr(autopilot, "_runner", Runner())
    monkeypatch.setattr(autopilot, "_enabled", on)
    monkeypatch.setattr(autopilot, "_path", path)
    service = TriggerService(
        session_factory,
        executor=None,
        send=send,
        enabled=on,
        runs_enabled=on,
        runner=Runner(),
        clock=lambda: clock["now"],
        scan=lambda text: True,
    )
    await service.act_now([uuid.UUID(trigger_id)])
    assert seen == []  # still within the quiet window
    clock["now"] = NOW + timedelta(seconds=autopilot.QUIET_SECONDS + 1)
    await service.act_now([uuid.UUID(trigger_id)])
    await asyncio.gather(*service._running)

    [(request, report)] = seen
    assert request.origin == f"{AUTOPILOT_ORIGIN_PREFIX}{trigger_id}" and request.writes == (
        autopilot.REPLY_TOOL,
    )
    assert request.max_usd == autopilot.MAX_USD and "browser.checkout" not in request.reads
    [seed] = request.seed_results
    assert [m["text"] for m in seed.data["messages"]] == [
        "can you book Nobu for 4 at 7 friday?",
        "thanks!!",
    ]
    assert report.sender == FRIEND and report.autopilot is True
    assert asked and autopilot.TARGET.get() is None  # only inside the run
    [summary] = outbox
    assert (
        "Booked Nobu" in summary and f"Texted {FRIEND}" in summary and "without asking" in summary
    )
    async with session_factory() as session:
        actions = (
            (
                await session.execute(
                    select(AuditLog.action).where(AuditLog.connector_name == "triggers")
                )
            )
            .scalars()
            .all()
        )
    assert {"autopilot_booked", "autopilot_reply_sent", "trigger_run"} <= set(actions)
    assert not autopilot._busy


# ── the page facts browser.act's bind adds on a reservation site ────────────


class Frame:
    def __init__(self, url: str, answer: Any = None, fail: bool = False) -> None:
        self.url, self.answer, self.fail = url, answer or {"card": False, "text": False}, fail

    async def evaluate(self, script):
        if self.fail:
            raise RuntimeError("frame went away mid-read")
        return self.answer

    def is_detached(self) -> bool:
        return False


def page(*frames: Frame) -> Any:
    return SimpleNamespace(main_frame=frames[0], frames=list(frames))


@pytest.mark.asyncio
async def test_booking_facts_read_card_fields_payment_words_and_payment_frames_conservatively():
    from services.tools.browser.act import _booking_facts
    from services.tools.browser.checkout import markers

    top = "https://www.opentable.com/booking/details"
    facts = [{"order_total": False, "saved_payment": False, "wallet": False}]
    words = {"words": "Complete reservation"}

    async def judge(*frames: Frame, answers=facts) -> dict[str, Any]:
        return await _booking_facts(page(*frames), answers, words, None)

    free = await judge(Frame(top), Frame("https://ads.example.net/x", {"card": False, "text": True}))
    assert free == {"payment": False, "unread": False, "words": "Complete reservation"}  # an ad's "fee" is not the page's
    assert (await judge(Frame(top, {"card": True, "text": False})))["payment"] is True
    assert (await judge(Frame(top, {"card": False, "text": True})))["payment"] is True
    assert (await judge(Frame(top), Frame("https://js.stripe.com/v3/elements")))["payment"] is True
    assert (await judge(Frame(top), Frame("https://other.example/x", fail=True)))["unread"] is True
    assert (await judge(Frame(top), answers=[{"order_total": True}]))["payment"] is True
    for text in ("A $25 deposit is required", "Credit card required to hold this table", "No-show fee: $50 per person"):
        assert markers.PAYMENT_TEXT_RE.search(text), text
    assert not markers.PAYMENT_TEXT_RE.search("Party of 4, Friday 7:00 PM. Complete reservation")
