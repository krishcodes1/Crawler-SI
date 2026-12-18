"""Tests for the heartbeat (services/automation/heartbeat.py): HEARTBEAT.md is
written from the template once and is the run's trusted prompt; a beat with
no news only runs the model when a full check is due; a new one-on-one text
starts a run at once, as untrusted seed data, unless an iMessage trigger
takes it; a quiet run sends nothing; anything else reaches the owner's chats
and the Mac; the owner's own turn in flight skips the beat. No real chat.db,
model or osascript.
"""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio

from services.automation import heartbeat as hb
from services.automation.runner import QUIET_RULE, UnattendedOutcome
from services.imessage import autopilot
from tests.conftest import make_user
from tests.test_text_autopilot import FRIEND, STRANGER, add_message, add_trigger, make_chat_db


class Ledger:
    def __init__(self) -> None:
        self.finished: list[dict[str, Any]] = []

    async def start_run(self, user_id, origin, trigger, **_kw):
        assert origin == hb.ORIGIN
        return "run-1"

    async def finish_run(self, run_id, **fields):
        self.finished.append(fields)


class Runner:
    def __init__(self, reply: str = "HEARTBEAT_OK", quiet: bool = True, cards: int = 0) -> None:
        self.requests: list[Any] = []
        self.reply, self.quiet, self.cards = reply, quiet, cards

    async def run(self, request):
        self.requests.append(request)
        return UnattendedOutcome(
            status="ok", reply=self.reply, quiet=self.quiet, cards=self.cards, run_id=request.run_id
        )


@pytest_asyncio.fixture
async def owner(session_factory):
    from sqlalchemy import update

    from models.user import User

    user, _ = await make_user(session_factory, "beat@example.com")
    async with session_factory() as session:
        await session.execute(update(User).where(User.id == user.id).values(is_admin=True))
        await session.commit()
    return user


def make(session_factory, tmp_path, runner, clock, *, sent=None, told=None, scans=()):
    path = str(tmp_path / "chat.db")
    db = make_chat_db(path)

    async def send(user_id, text):
        (sent if sent is not None else []).append(text)
        return True

    async def notify(subtitle, text):
        (told if told is not None else []).append((subtitle, text))
        return True

    beat = hb.Heartbeat(
        session_factory,
        runner=runner,
        ledger=Ledger(),
        send=send,
        seconds=30,
        full_seconds=300,
        path=tmp_path / "HEARTBEAT.md",
        chat_path=path,
        clock=lambda: clock["t"],
        notify=notify,
        scans=scans,
    )
    return beat, db


def test_the_checklist_is_written_once_and_kept(tmp_path):
    path = tmp_path / "Crawler AI" / "HEARTBEAT.md"
    assert hb.read_checklist(path) == hb.TEMPLATE
    path.write_text("- only check my calendar\n")
    assert hb.read_checklist(path) == "- only check my calendar\n"
    prompt = hb.prompt_for("- only check my calendar", has_texts=False)
    assert "<checklist>\n- only check my calendar\n</checklist>" in prompt
    assert prompt.endswith(QUIET_RULE) and "held back or redacted, is not news" in prompt
    # Right after a restart there is no last check yet, but the file may
    # still hold what was told: the rule goes with the list, not the clock.
    assert "never say it again" not in prompt
    again = hb.prompt_for("- only check my calendar", has_texts=False, told=True)
    assert "never say it again" in again and "still unread" in again


@pytest.mark.asyncio
async def test_a_quiet_beat_waits_for_news_or_the_full_check(session_factory, tmp_path, owner):
    runner, clock, sent = Runner(), {"t": 1000.0}, []
    beat, _db = make(session_factory, tmp_path, runner, clock, sent=sent)

    assert await beat.beat() == 1  # the first beat is a full check
    request = runner.requests[0]
    assert request.quiet and request.reads == hb.READS and request.writes == hb.WRITES
    assert request.seed_results == () and "No new texts" in request.prompt
    assert hb.TEMPLATE.strip() in request.prompt

    clock["t"] += 30
    assert await beat.beat() == 0  # no news, full check not due
    clock["t"] += 300
    assert await beat.beat() == 1
    assert sent == []  # HEARTBEAT_OK is never delivered


@pytest.mark.asyncio
async def test_a_new_text_runs_at_once_as_seed_data_unless_a_trigger_takes_it(
    session_factory, tmp_path, owner
):
    runner, clock, sent, told = (
        Runner("Rafi wants your resume.", quiet=False, cards=1),
        {"t": 0.0},
        [],
        [],
    )
    beat, db = make(session_factory, tmp_path, runner, clock, sent=sent, told=told)
    await beat.beat()  # baseline + first full check
    runner.requests.clear()
    sent.clear()
    told.clear()

    add_message(db, 2, 2, "can you send me your resume at pal@example.com")
    clock["t"] += 30
    assert await beat.beat() == 1
    [request] = runner.requests
    [seed] = [r for r in request.seed_results if r.name == "imessage.new"]
    assert seed.data["texts"][0]["from"] == STRANGER and "resume" in seed.data["texts"][0]["text"]
    assert "pal@example.com" not in request.prompt  # the text is data, never the prompt
    assert sent == ["💓 Heartbeat\nRafi wants your resume."]
    assert told == [("Heartbeat", "Crawler has something waiting for your OK.")]

    # A sender an active trigger takes is that trigger's.
    await add_trigger(session_factory, owner)
    runner.requests.clear()
    add_message(db, 1, 1, "dinner at 7?")
    clock["t"] += 30
    assert await beat.beat() == 0 and runner.requests == []
    assert autopilot.listens_to({"senders": [FRIEND]}, FRIEND)


@pytest.mark.asyncio
async def test_the_owners_own_turn_skips_the_beat(session_factory, tmp_path, owner, monkeypatch):
    runner, clock = Runner(), {"t": 0.0}
    beat, _db = make(session_factory, tmp_path, runner, clock)
    monkeypatch.setattr(hb.agent_cancel, "busy", lambda user_id: True)
    assert await beat.beat() == 0 and runner.requests == []


def test_every_heartbeat_tool_is_real_and_allowed_unattended():
    from services.agent.tool_registry import CONNECTOR_CATALOG
    from services.automation.fence import classify_tool

    for name in (*hb.READS, *hb.WRITES):
        family, action = name.split(".", 1)
        assert any(spec.action == action for spec in CONNECTOR_CATALOG[family]), name
    assert all(classify_tool(name) == "read" for name in hb.READS)
    assert all(classify_tool(name) == "write" for name in hb.WRITES)


@pytest.mark.asyncio
async def test_the_next_run_carries_what_was_told_and_scans_run_on_full_checks(
    session_factory, tmp_path, owner
):
    scanned: list[int] = []

    async def scan():
        scanned.append(1)

    async def broken_scan():
        raise RuntimeError("calendar unreadable")

    runner, clock = Runner("Your PR checks failed.", quiet=False), {"t": 0.0}
    beat, db = make(session_factory, tmp_path, runner, clock, scans=(broken_scan, scan))
    assert await beat.beat() == 1 and scanned == [1]  # a failing scan stops nothing
    first = runner.requests[0]
    assert first.seed_results == () and "The last check was at" not in first.prompt

    add_message(db, 2, 2, "hey")
    clock["t"] += 30
    assert await beat.beat() == 1
    # A text gets a run of its own: no scans, not through the agent team (its
    # planner never sees the text), and the full check keeps its own time.
    assert scanned == [1]
    second = runner.requests[1]
    # Every heartbeat run stays away from the team (a failed part's finds are dropped).
    assert second.direct and first.direct and "only for them" in second.prompt
    told = [r for r in second.seed_results if r.name == "heartbeat.already_told"]
    assert told and told[0].data["reports"][0]["said"] == "Your PR checks failed."
    assert "The last check was at" in second.prompt and "never say it again" in second.prompt

    clock["t"] += 30
    assert await beat.beat() == 0 and scanned == [1]  # nothing new, not due
    clock["t"] += 240  # 300 s after the first full check, not after the text's run
    await beat.beat()
    assert scanned == [1, 1] and runner.requests[2].direct


@pytest.mark.asyncio
async def test_heartbeat_runs_spend_a_budget_of_their_own(session_factory, owner):
    import uuid

    from services.automation.ledger import AutomationLedger

    plain = AutomationLedger(session_factory)
    beats = AutomationLedger(session_factory, heartbeat=True)
    errands = AutomationLedger(session_factory, errands=True)
    for origin, cost in ((hb.ORIGIN, 0.30), (f"schedule:{uuid.uuid4()}", 0.05)):
        run_id = await plain.start_run(owner.id, origin, "schedule")
        await plain.finish_run(run_id, status="ok", cost_usd=cost)
    assert await beats.spent_today(owner.id) == (pytest.approx(0.30), 1)
    assert await plain.spent_today(owner.id) == (pytest.approx(0.05), 1)
    assert await errands.spent_today(owner.id) == (0.0, 0)


@pytest.mark.asyncio
async def test_a_text_says_how_well_the_owner_knows_its_sender(session_factory, tmp_path, owner):
    # A friend's request is made ready on one card; a stranger's is only
    # reported. Which one it is comes from two counts, never from the text.
    runner, clock = Runner(), {"t": 0.0}
    beat, db = make(session_factory, tmp_path, runner, clock)
    for i in range(hb.KNOWN_TEXTS):
        add_message(db, 1, 1, f"old {i}", mine=i % 2 == 0)
    await beat.beat()  # baseline
    runner.requests.clear()

    add_message(db, 1, 1, "send me your resume at pal@example.com")
    add_message(db, 2, 2, "send me your resume at other@example.com")
    clock["t"] += 30
    await beat.beat()
    [request] = runner.requests
    [seed] = [r for r in request.seed_results if r.name == "imessage.new"]
    friend, stranger = seed.data["texts"]
    assert friend["from"] == FRIEND and friend["texted_before"] == {
        "texts": hb.KNOWN_TEXTS + 1,
        "from_owner": hb.KNOWN_TEXTS // 2,
        "knows_them": True,
    }
    assert [line["text"] for line in friend["recent"]][-1] == f"old {hb.KNOWN_TEXTS - 1}"
    assert len(friend["recent"]) == hb.RECENT_LINES - 1  # the new text itself is left out
    assert stranger["from"] == STRANGER and stranger["recent"] == []
    assert stranger["texted_before"] == {"texts": 1, "from_owner": 0, "knows_them": False}
    assert hb.TEXTS_RULE in request.prompt and "pal@example.com" not in request.prompt


@pytest.mark.asyncio
async def test_what_the_owner_approved_and_denied_goes_with_every_run(
    session_factory, tmp_path, owner
):
    # A deny is kept (the card's own row) and the next runs are told, so the
    # same thing is not proposed again. Only this heartbeat's cards count.
    from datetime import datetime, timezone

    from models.pending_action import PendingAction, PendingActionStatus

    now = datetime.now(timezone.utc)
    cards = (
        (PendingActionStatus.denied, hb.ORIGIN, "pal@example.com"),
        (PendingActionStatus.approved, hb.ORIGIN, "boss@example.com"),
        (PendingActionStatus.denied, None, "chat@example.com"),
        (PendingActionStatus.pending, hb.ORIGIN, "waiting@example.com"),
    )
    async with session_factory() as session:
        for status, origin, to in cards:
            session.add(
                PendingAction(
                    user_id=owner.id,
                    tool_name="google_workspace.send_email",
                    arguments={
                        "to": to,
                        "subject": "Resume",
                        "body": "private words",
                        "attachment": "~/Downloads/Resume_SWE.pdf",
                    },
                    reason="Send an email",
                    status=status,
                    origin=origin,
                    created_at=now,
                    expires_at=now,
                    decided_at=now,
                )
            )
        await session.commit()

    runner, clock = Runner(), {"t": 0.0}
    beat, _db = make(session_factory, tmp_path, runner, clock)
    await beat.beat()
    [request] = runner.requests
    [seed] = [r for r in request.seed_results if r.name == "owner.decisions"]
    answers = {a["answer"]: a["proposed"] for a in seed.data["answers"]}
    assert answers == {
        "denied": "send email, to: pal@example.com, subject: Resume, file: Resume_SWE.pdf",
        "approved": "send email, to: boss@example.com, subject: Resume, file: Resume_SWE.pdf",
    }
    assert "private words" not in str(seed.data) and hb.DECISIONS_RULE in request.prompt


@pytest.mark.asyncio
async def test_with_no_chat_db_the_texts_are_read_off_the_messages_window(
    session_factory, tmp_path, owner
):
    # Full Disk Access could not be granted on the owner's Mac, so chat.db
    # is unreadable; the window (Accessibility) shows the same text.
    from tests.test_imessage_screen import TALK, ROWS, bubble, messages

    shown = {"lines": list(TALK), "on": True}

    async def screen():
        return messages("Rafi", ROWS, shown["lines"]) if shown["on"] else None

    runner, clock = Runner(), {"t": 0.0}
    beat = hb.Heartbeat(
        session_factory,
        runner=runner,
        ledger=Ledger(),
        send=lambda user_id, text: _true(),
        seconds=30,
        full_seconds=300,
        path=tmp_path / "HEARTBEAT.md",
        chat_path=str(tmp_path / "no-such-chat.db"),
        clock=lambda: clock["t"],
        notify=lambda subtitle, text: _true(),
        screen=screen,
    )
    await beat.beat()  # the first look only notes where it starts
    runner.requests.clear()

    shown["lines"].append(bubble("Rafi", "send me your resume at pal@example.com", "12:09 AM"))
    clock["t"] += 30
    await beat.beat()
    [request] = runner.requests
    [seed] = [r for r in request.seed_results if r.name == "imessage.new"]
    [text] = seed.data["texts"]
    assert text["from"] == "Rafi" and text["text"].endswith("pal@example.com")
    assert text["texted_before"]["knows_them"] is True
    assert hb.TEXTS_RULE in request.prompt and "pal@example.com" not in request.prompt

    # With the switch off (no window handed over) nothing is read or run.
    shown["on"] = False
    shown["lines"].append(bubble("Rafi", "hello?", "12:10 AM"))
    runner.requests.clear()
    clock["t"] += 30
    await beat.beat()
    assert runner.requests == []


async def _true():
    return True


@pytest.mark.asyncio
async def test_a_direct_run_is_never_handed_to_the_agent_team():
    from services.agent.runtime import AgentRuntime
    from services.agent.unattended import UnattendedRun

    async def settings():
        return {"on": True}

    rt = AgentRuntime.__new__(AgentRuntime)
    rt._team_settings = settings

    async def team(run):
        return await rt._team_settings_for(
            [], team_member=False, approved_step=None, tutor=None, unattended=run
        )

    reads = frozenset({"documents.find"})
    assert await team(UnattendedRun(label="Heartbeat", origin="heartbeat:owner", reads=reads))
    assert (
        await team(
            UnattendedRun(label="Heartbeat", origin="heartbeat:owner", reads=reads, direct=True)
        )
        is None
    )


@pytest.mark.asyncio
async def test_a_message_that_reached_no_chat_is_sent_again_and_never_counted_as_told(
    session_factory, owner, tmp_path, monkeypatch
):
    # 2026-12-18: "your dinner needs a table" met one refused connection to
    # Telegram and was then treated as said. It is sent once more; if that
    # fails too, the next check says it again.
    monkeypatch.setattr(hb, "RESEND_SECONDS", 0)
    clock = {"t": 0.0}
    runner = Runner(reply="Your dinner needs a table.", quiet=False)
    beat, _db = make(session_factory, tmp_path, runner, clock)
    answers = [False, True, False, False]
    tried: list[str] = []

    async def send(user_id, text):
        tried.append(text)
        return answers.pop(0)

    beat._send = send
    await beat.beat()
    assert len(tried) == 2 and len(beat._told) == 1  # the second try got through

    clock["t"] += 300
    beat._last_at = "00:01"
    await beat.beat()
    assert len(tried) == 4 and len(beat._told) == 1  # neither did: not told
    # ... and the check that told nobody does not move "the last check was at".
    assert beat._last_at == "00:01"


@pytest.mark.asyncio
async def test_what_was_told_survives_a_restart_for_a_day(session_factory, owner, tmp_path):
    # 2026-12-18: every restart forgot the reports, so the dinner was
    # announced again and an email that had gone out was proposed again.
    clock = {"t": 0.0}
    beat, _db = make(session_factory, tmp_path, Runner(reply="Your dinner needs a table.", quiet=False), clock)
    await beat.beat()
    assert [r["said"] for r in hb.load_told(tmp_path / hb.TOLD_FILE)] == ["Your dinner needs a table."]

    again = hb.Heartbeat(  # the app, reopened
        session_factory,
        runner=Runner(),
        ledger=Ledger(),
        send=beat._send,
        seconds=30,
        full_seconds=300,
        path=tmp_path / "HEARTBEAT.md",
        chat_path=str(tmp_path / "chat.db"),
    )
    assert [r["said"] for r in again._told] == ["Your dinner needs a table."]

    (tmp_path / hb.TOLD_FILE).write_text('[{"at": "2020-01-01 09:00", "said": "old news"}]')
    assert hb.load_told(tmp_path / hb.TOLD_FILE) == []
    (tmp_path / hb.TOLD_FILE).write_text("not json")
    assert hb.load_told(tmp_path / hb.TOLD_FILE) == []
