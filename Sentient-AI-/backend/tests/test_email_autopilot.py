"""Tests for the email autopilot (services/imessage/autopilot.py for email.new,
POST /api/triggers/email, POST /api/triggers/{id}/check): an email from a
listed sender whose receiving server vouched for it (DKIM or DMARC aligned)
books a free table and is answered by a Gmail reply to that email only; a
sender that fails authentication, or a page that asks for payment, gets
nothing but a line for the owner; the owner's one click turns on both
trigger switches and makes (or updates) one trigger checked every minute;
"Check now" checks at most once every 10 s.

Why it exists: an email-triggered agent with a signed-in browser is the
"lethal trifecta"; each rule here is one of the walls that keep a forged or
injected email from booking, paying or mailing anyone but the requester.
In-memory SQLite, fake Gmail, browser and runner; no network, no model.
"""

from __future__ import annotations

import base64
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select

from core.config import settings
from services import activity
from services.agent import cancel
from services.agent.approvals import InMemoryApprovalStore
from services.agent.runtime import AgentRuntime
from services.agent.tool_registry import (
    ConnectorSpec,
    ConnectorToolExecutor,
    RuntimePermissionAdapter,
    build_tools,
)
from services.agent.unattended import AUTOPILOT_ORIGIN_PREFIX, UnattendedRun
from services.automation.runner import UnattendedOutcome
from services.imessage import autopilot
from services.notifications.event_triggers import TriggerService
from services.security.mail_checks import authenticated_sender
from services.security.mail_facts import facts_from_gmail
from services.triggers import sources as src
from tests.conftest import auth_headers, make_user, use_provider
from tests.test_browser_act_card import gate as _gate
from tests.test_computer_precheck import RecordingAudit, Script, call, calls
from tests.test_text_autopilot import DONE, REPLY, SITE, FakeAct
from tests.test_trigger_service import (
    T0,
    Clock,
    FakeExecutor,
    Outbox,
    add_trigger,
    audit_rows,
    connector,
    events,
    mail,
    switch,
)

U1 = "11111111-1111-4111-8111-111111111111"
PAL = "pal@gmail.com"
GOOD_AR = (
    "mx.google.com; dkim=pass header.i=@gmail.com header.s=20230601 header.b=abc; "
    "spf=pass (google.com: domain of pal@gmail.com designates 1.2.3.4 as permitted sender) "
    "smtp.mailfrom=pal@gmail.com; dmarc=pass (p=NONE sp=QUARANTINE dis=NONE) header.from=gmail.com"
)


@pytest.fixture(autouse=True)
def _fresh():
    activity.reset()
    autopilot._busy.clear()
    yield
    activity.reset()
    autopilot._busy.clear()


def raw_gmail(sender: str = f"Pal <{PAL}>", ar: str = GOOD_AR, reply_to: str = "", extra_ar: str = "") -> dict:
    """A Gmail messages.get(format=full) answer."""
    headers = []
    if extra_ar:  # a copy the sender wrote, below the provider's own
        headers.append({"name": "Authentication-Results", "value": extra_ar})
    headers = [{"name": "Authentication-Results", "value": ar}, *headers] if ar else headers
    headers += [{"name": "From", "value": sender}, {"name": "Subject", "value": "dinner"}]
    if reply_to:
        headers.append({"name": "Reply-To", "value": reply_to})
    body = base64.urlsafe_b64encode(b"book a table for tomorrow").decode()
    return {
        "id": "m1",
        "threadId": "t1",
        "labelIds": ["INBOX"],
        "payload": {"headers": headers, "mimeType": "text/plain", "body": {"data": body}},
    }


# -- who sent it ---------------------------------------------------------------------


def test_only_a_sender_the_receiving_server_vouched_for_counts():
    assert authenticated_sender(facts_from_gmail(raw_gmail())) == PAL
    # DKIM aligned with the From is enough without a DMARC record.
    dkim_only = GOOD_AR.replace("dmarc=pass", "dmarc=none")
    assert authenticated_sender(facts_from_gmail(raw_gmail(ar=dkim_only))) == PAL
    refused = {
        "DMARC and DKIM fail": GOOD_AR.replace("dkim=pass", "dkim=fail").replace("dmarc=pass", "dmarc=fail"),
        "DKIM signed by another domain, no DMARC": GOOD_AR.replace("@gmail.com header.s", "@mailer.example header.s").replace(
            "dmarc=pass", "dmarc=none"
        ),
        "SPF alone": "mx.google.com; spf=pass smtp.mailfrom=pal@gmail.com",
        "no provider verdict": "",
        "a verdict the provider did not write": GOOD_AR.replace("mx.google.com;", "mx.evil.example;"),
    }
    for why, ar in refused.items():
        assert authenticated_sender(facts_from_gmail(raw_gmail(ar=ar))) == "", why
    # A reply would go to Reply-To: it must be the sender itself.
    assert authenticated_sender(facts_from_gmail(raw_gmail(reply_to="thief@evil.example"))) == ""
    assert authenticated_sender(facts_from_gmail(raw_gmail(reply_to=PAL))) == PAL
    # A From that mail apps read two ways, or whose domain is not the one checked.
    assert authenticated_sender(facts_from_gmail(raw_gmail(sender=f"{PAL} <boss@corp.example>"))) == ""


# -- the run, through the real runtime --------------------------------------------------

CAPS = ("browser_control", "browser_act", "event_triggers", "trigger_runs")
TOOLS = build_tools(
    [ConnectorSpec("google_workspace", granted_scopes=("gmail.read", "gmail.compose"))],
    enabled_capabilities=frozenset(CAPS),
)


class GmailExecutor(ConnectorToolExecutor):
    """The real executor for the browser; Gmail calls are recorded, not sent."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.gmail: list[tuple[str, dict[str, Any], bool]] = []

    async def execute(self, tool_name, arguments, user_id, approved=False, **kw):  # type: ignore[override]
        if tool_name.startswith("google_workspace"):
            self.gmail.append((tool_name, dict(arguments), approved))
            return {"ok": True, "result": {"status": "sent", "to": [PAL]}}
        return await super().execute(tool_name, arguments, user_id, approved=approved, **kw)


@pytest.fixture
def live(monkeypatch):
    cancel.clear(U1)
    state = {"live": True}

    async def is_live(_report):
        return state["live"]

    monkeypatch.setattr(autopilot, "live", is_live)
    yield state
    cancel.clear(U1)


async def run_email_turn(act: FakeAct, *steps, book: bool = True):
    gate = _gate(*CAPS, telegram_enabled=True)
    executor = GmailExecutor(session_factory=None, capability_gate=gate, act_toolkit=act)
    runtime = AgentRuntime(
        config=settings,
        permission_engine=RuntimePermissionAdapter(capability_gate=gate),
        tool_executor=executor,
        audit_service=RecordingAudit(),
        approval_store=InMemoryApprovalStore(),
    )
    trigger_id = str(uuid.uuid4())
    run = UnattendedRun(
        label=autopilot.EMAIL_LABEL,
        origin=f"{AUTOPILOT_ORIGIN_PREFIX}{trigger_id}",
        reads=frozenset(autopilot.READS),
        writes=frozenset({autopilot.EMAIL_REPLY_TOOL}),
        max_rounds=autopilot.MAX_ROUNDS,
    )
    report = autopilot.Report(trigger_id, U1, PAL, book, autopilot.EMAIL, "m1")
    use_provider(runtime, Script(*steps))
    token = autopilot.TARGET.set(report)
    try:
        response = await runtime.chat(
            messages=[{"role": "user", "content": autopilot.task_prompt(autopilot.EMAIL_PROMPT, PAL, "m1")}],
            tools=TOOLS,
            user_id=U1,
            channel=None,
            unattended=run,
        )
    finally:
        autopilot.TARGET.reset(token)
    return response, report, executor


@pytest.mark.asyncio
async def test_a_free_table_is_booked_and_the_sender_gets_a_reply(live):
    act = FakeAct()
    response, report, executor = await run_email_turn(
        act,
        call("a1", "browser.act", action="click", ref="e2"),  # a time slot
        call("a2", "browser.act", action="click", ref="e5"),  # "Complete reservation"
        call("a3", "google_workspace.reply", message_id="m1", body=REPLY),
        DONE,
    )
    assert response.pending_approvals == [] and response.blocked_actions == []
    assert [p["ref"] for p in act.ran] == ["e2", "e5"]
    assert report.booked_on == [SITE] and report.replies == [REPLY]
    # One reply, to the email that started the run, never to everyone on it.
    assert executor.gmail == [
        ("google_workspace.reply", {"message_id": "m1", "body": REPLY, "reply_all": False}, True)
    ]


@pytest.mark.asyncio
async def test_a_reply_to_another_email_or_to_everyone_is_refused(live):
    act = FakeAct()
    response, report, executor = await run_email_turn(
        act,
        calls(
            ("a1", "google_workspace.reply", {"message_id": "m2", "body": REPLY}),
            ("a2", "google_workspace.reply", {"message_id": "m1", "body": REPLY, "reply_all": True}),
        ),
        DONE,
    )
    assert executor.gmail == [] and report.replies == [] and response.pending_approvals == []
    assert len(response.blocked_actions) == 2


@pytest.mark.asyncio
async def test_a_paid_booking_becomes_a_card_and_nobody_is_mailed(live):
    act = FakeAct(payment=True)
    response, report, executor = await run_email_turn(
        act,
        calls(
            ("a1", "browser.act", {"action": "click", "ref": "e5"}),
            ("a2", "google_workspace.reply", {"message_id": "m1", "body": REPLY}),
        ),
        DONE,
    )
    assert act.ran == [] and executor.gmail == []
    assert [p.tool_name for p in response.pending_approvals] == ["browser.act"]
    assert report.payment_stop is True and report.replies == []


@pytest.mark.asyncio
async def test_with_book_without_asking_off_the_reply_waits_for_a_card(live):
    response, report, executor = await run_email_turn(
        FakeAct(), call("a1", "google_workspace.reply", message_id="m1", body=REPLY), book=False
    )
    assert executor.gmail == [] and report.replies == []
    assert [p.tool_name for p in response.pending_approvals] == ["google_workspace.reply"]


def test_the_email_run_gets_its_own_rules():
    report = autopilot.Report("t", U1, PAL, True, autopilot.EMAIL, "m1")
    token = autopilot.TARGET.set(report)
    try:
        assert autopilot.system_prompt() == autopilot.EMAIL_SYSTEM_PROMPT
        assert "Reply only to message m1" in autopilot.task_prompt("Do it.", PAL, "m1")
    finally:
        autopilot.TARGET.reset(token)
    assert autopilot.system_prompt() == autopilot.SYSTEM_PROMPT


# -- the sweeper: who may start a run -----------------------------------------------------


class Runner:
    """The autopilot runner: books and replies as the run would."""

    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def run(self, request):
        report = autopilot.TARGET.get()
        self.requests.append((request, report))
        report.booked_on.append(SITE)
        report.replies.append(REPLY)
        return UnattendedOutcome(status="ok", reply="Booked Nobu for 4 at 7 tomorrow.", run_id=request.run_id)


def gmail_with(security: dict, *rows: dict) -> dict:
    return {
        "get_messages": {"ok": True, "result": {"items": list(rows)}},
        "get_message_security": {"ok": True, "result": facts_from_gmail(security)},
    }


@pytest_asyncio.fixture
async def watch(session_factory, monkeypatch):
    """The owner's email watch on a Gmail account, and a sweeper wired to a
    fake Gmail, runner and outbox."""
    user, _ = await make_user(session_factory, "watch@example.com")
    row = await connector(session_factory, user)
    async with session_factory() as session:
        trigger = await autopilot.watch_email(session, user.id, row, [PAL], True)
    # Past its baseline, due now.
    async with session_factory() as session:
        from models.event_trigger import EventTrigger

        stored = await session.get(EventTrigger, trigger.id)
        stored.baseline_at = T0
        stored.cursor = {"watermark": T0.isoformat(), "seen": []}
        stored.next_check_at = T0
        await session.commit()
    runner = Runner()
    monkeypatch.setattr(autopilot, "_runner", runner)
    monkeypatch.setattr(autopilot, "_email_enabled", None)

    def make(security: dict, *rows: dict) -> SimpleNamespace:
        outbox = Outbox()
        svc = TriggerService(
            session_factory,
            executor=FakeExecutor(gmail_with(security, *rows)),
            send=outbox.send,
            enabled=switch(True),
            runs_enabled=switch(True),
            runner=runner,
            clock=Clock(),
            scan=lambda text: True,
        )
        return SimpleNamespace(svc=svc, outbox=outbox, runner=runner, user=user, trigger_id=trigger.id)

    return make


def pal_mail(ident: str = "m1") -> dict:
    return mail(ident, subject="dinner", sender=f"Pal <{PAL}>")


@pytest.mark.asyncio
async def test_a_vouched_for_listed_sender_starts_one_run_and_the_owner_sees_the_outcome(watch, session_factory):
    rig = watch(raw_gmail(), pal_mail())
    await rig.svc.sweep_once()
    await rig.svc.wait_idle()
    [(request, report)] = rig.runner.requests
    assert request.origin == f"{AUTOPILOT_ORIGIN_PREFIX}{rig.trigger_id}"
    assert request.writes == (autopilot.EMAIL_REPLY_TOOL,) and "browser.checkout" not in request.reads
    [seed] = request.seed_results
    assert seed.data["email_from"] == PAL and seed.data["emails"][0]["text"].startswith("SECRET BODY")
    assert (report.source, report.sender, report.message_id) == (autopilot.EMAIL, PAL, "m1")
    # The owner hears it on a linked channel, and the buddy shows it either way.
    [(_uid, summary)] = rig.outbox.sent
    assert f"Replied to {PAL}" in summary and "without asking" in summary
    lines = [r["text"] for r in activity.summary(rig.user.id, pending=[], watching=[])["recent"]]
    assert f'Replied to {PAL} for "Do what my emails ask"' in lines
    assert 'Booked a table on www.opentable.com for "Do what my emails ask"' in lines
    actions = {row.action for row in await audit_rows(session_factory)}
    assert {"autopilot_booked", "autopilot_reply_sent", "trigger_run"} <= actions


@pytest.mark.asyncio
async def test_a_sender_that_fails_authentication_does_nothing_but_leave_a_line(watch, session_factory):
    forged = GOOD_AR.replace("dkim=pass", "dkim=fail").replace("dmarc=pass", "dmarc=fail")
    rig = watch(raw_gmail(ar=forged), pal_mail())
    await rig.svc.sweep_once()
    await rig.svc.wait_idle()
    assert rig.runner.requests == [] and rig.outbox.sent == []
    [event] = await events(session_factory, rig.trigger_id)
    assert (event.status, event.note) == ("suppressed", "sender_not_verified")
    lines = [r["text"] for r in activity.summary(rig.user.id, pending=[], watching=[])["recent"]]
    assert lines[0].startswith('Ignored 1 email(s) for "Do what my emails ask"')
    assert "autopilot_sender_not_verified" in {row.action for row in await audit_rows(session_factory)}


@pytest.mark.asyncio
async def test_a_sender_not_on_the_list_is_never_even_queued(watch, session_factory):
    rig = watch(raw_gmail(sender="Stranger <stranger@gmail.com>"), mail("m9", sender="Stranger <stranger@gmail.com>"))
    await rig.svc.sweep_once()
    await rig.svc.wait_idle()
    assert rig.runner.requests == [] and await events(session_factory, rig.trigger_id) == []


# -- the owner's click ---------------------------------------------------------------------


@pytest_asyncio.fixture
async def app_state(session_factory):
    from main import app
    from services.installation import InstallationService

    saved = dict(app.state._state)
    app.state.installation = InstallationService(session_factory)
    yield app.state
    app.state._state.clear()
    app.state._state.update(saved)


async def make_owner(session_factory, email: str = "owner@example.com"):
    from models.user import User

    user, token = await make_user(session_factory, email)
    async with session_factory() as session:
        (await session.get(User, user.id)).is_admin = True
        await session.commit()
    return user, auth_headers(token)


async def email_triggers(session_factory, user_id) -> list[Any]:
    from models.event_trigger import EventTrigger

    async with session_factory() as session:
        return list(
            (await session.execute(select(EventTrigger).where(EventTrigger.user_id == user_id))).scalars()
        )


@pytest.mark.asyncio
async def test_one_click_turns_on_both_switches_and_one_trigger_checked_every_minute(
    client, session_factory, app_state
):
    owner, headers = await make_owner(session_factory)
    # No Google yet: nothing to watch.
    gone = await client.post("/api/triggers/email", json={"senders": [PAL]}, headers=headers)
    assert gone.status_code == 409
    account = await connector(session_factory, owner)
    # No address given: the account's own, read off its newest sent mail.
    app_state.triggers = SimpleNamespace(
        executor=FakeExecutor({"get_messages": {"ok": True, "result": {"items": [{"from": "Me <me@gmail.com>"}]}}})
    )
    first = await client.post("/api/triggers/email", json={}, headers=headers)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["filters"]["senders"] == ["me@gmail.com"] and body["autopilot"] is False
    assert body["interval_minutes"] == src.OWNER_EMAIL_INTERVAL == 1 and body["mode"] == "run_task"
    assert {"event_triggers", "trigger_runs"} <= set(await app_state.installation.enabled_keys())

    again = await client.post(
        "/api/triggers/email", json={"senders": ["me@gmail.com", PAL], "book_without_asking": True}, headers=headers
    )
    assert again.status_code == 200 and again.json()["id"] == body["id"]
    [row] = await email_triggers(session_factory, owner.id)
    assert row.filters == {"senders": ["me@gmail.com", PAL], "autopilot": True}
    assert row.autopilot is True and row.connector_id == account and row.status == "active"


@pytest.mark.asyncio
async def test_only_the_owner_may_turn_on_the_email_watch(client, session_factory, app_state):
    guest, token = await make_user(session_factory, "guest@example.com")
    await connector(session_factory, guest)
    refused = await client.post("/api/triggers/email", json={"senders": [PAL]}, headers=auth_headers(token))
    assert refused.status_code == 403
    assert await email_triggers(session_factory, guest.id) == []
    assert "trigger_runs" not in await app_state.installation.enabled_keys()


def test_one_minute_checks_are_the_owner_email_watch_alone():
    assert src.interval_for("email.new", 1, owner=True) == (1, None)
    assert src.interval_for("email.new", 1)[0] is None
    assert src.interval_for("canvas.grade", 1, owner=True)[0] is None


@pytest.mark.asyncio
async def test_no_tool_can_change_the_email_watch(session_factory):
    from services.tools.triggers import TriggerToolkit

    user, _ = await make_user(session_factory, "watch-tool@example.com")
    account = await connector(session_factory, user)
    async with session_factory() as session:
        row = await autopilot.watch_email(session, user.id, account, [PAL], False)
    kit = TriggerToolkit(session_factory, runner_available=lambda: True)
    _row, refusal = await kit._change(
        str(user.id), "update", {"trigger_id": str(row.id), "senders": ["x@evil.example"]}
    )
    assert refusal is not None and refusal["rule"] == "imessage_owner_only"
    # Pausing stays possible.
    _row, refusal = await kit._change(str(user.id), "update", {"trigger_id": str(row.id), "paused": True})
    assert refusal is None


# -- Check now ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_now_checks_at_once_and_at_most_every_ten_seconds(client, session_factory, app_state):
    from api.routes import triggers as routes

    routes._last_check.clear()
    owner, token = await make_user(session_factory, "check@example.com")
    other, other_token = await make_user(session_factory, "check-other@example.com")
    account = await connector(session_factory, owner)
    trigger_id = await add_trigger(session_factory, owner, account, label="Dinner", next_check_at=T0.replace(year=2030))
    svc = TriggerService(
        session_factory, executor=FakeExecutor(), send=Outbox().send, enabled=switch(True), clock=Clock()
    )
    app_state.triggers = svc
    url = f"/api/triggers/{trigger_id}/check"
    assert (await client.post(url, headers=auth_headers(other_token))).status_code == 404
    ok = await client.post(url, headers=auth_headers(token))
    assert ok.status_code == 202 and ok.json() == {"trigger_id": str(trigger_id), "checking": True}
    await svc.wait_idle()
    lines = [r["text"] for r in activity.summary(owner.id, pending=[], watching=[])["recent"]]
    assert lines == ['Checked your email for "Dinner": nothing new']
    again = await client.post(url, headers=auth_headers(token))
    assert again.status_code == 429 and int(again.headers["Retry-After"]) <= 10
    app_state.triggers = TriggerService(session_factory, executor=FakeExecutor(), enabled=switch(False))
    routes._last_check.clear()
    assert (await client.post(url, headers=auth_headers(token))).status_code == 409
    routes._last_check.clear()
