"""Tests for "Use my browser" in the agent runtime: with the switch on and a turn
the owner started, a step in their chosen browser runs in the same turn with no
card; a sensitive site, an order step, a send on a mail, chat or social site, a
download and a shortcut keep their card; an order over the spending limit gets
no card at all, and an approved one writes the purchase rows; unattended runs
never act there; with the switch off every act keeps its card, as before.

These drive the real runtime, permission adapter, executor and computer
toolkit over the in-memory fake desktop with a scripted model; the owner's
browser is faked (``my_browser.run`` answers the tab's address).
"""

from __future__ import annotations

import dataclasses
import uuid
from decimal import Decimal
from typing import Any, Optional

import pytest
from sqlalchemy import select

from core.config import settings
from models.audit import AuditLog
from models.user import User
from services.agent import cancel
from services.agent.approvals import InMemoryApprovalStore
from services.agent.my_browser import MyBrowserDesktop, covers
from services.agent.providers import LLMResponse
from services.agent.runtime import AgentRuntime
from services.agent.tool_registry import (
    ConnectorToolExecutor,
    RuntimePermissionAdapter,
    build_tools,
)
from services.agent.unattended import UNATTENDED_FENCE_POLICY, UnattendedRun
from services.tools.computer import backend as computer_backend
from services.tools.computer import my_browser
from services.tools.computer.backend_fake import FakeBackend
from services.tools.computer.toolkit import ComputerToolkit
from tests.test_computer_control_wiring import _gate
from tests.test_computer_precheck import RecordingAudit, Script, call
from tests.test_my_browser_toolkit import CHROME, Tab, cart_page, chrome_desktop, ref

U1 = "11111111-1111-4111-8111-111111111111"
ACT = "desktop.act"
TOOLS = build_tools([], enabled_capabilities=frozenset({"computer_control", "my_browser"}))
OBSERVE = call("o1", "desktop.observe", action="outline")
DONE = LLMResponse(content="Done.")


@pytest.fixture(autouse=True)
def _desk(monkeypatch):
    monkeypatch.setattr(
        computer_backend, "select_backend", lambda name: FakeBackend(available=(True, ""))
    )
    monkeypatch.setattr(my_browser, "default_app", lambda: CHROME)
    cancel.clear(U1)
    yield
    cancel.clear(U1)


@pytest.fixture
def tab(monkeypatch):
    found = Tab()
    monkeypatch.setattr(my_browser, "run", found)
    return found


def gate(on: bool = True):
    """The owner's report with computer control on and "Use my browser" on or
    off. (Tests have no real Mac, so the switch's status is set to on.)"""
    base = _gate("computer_control")

    async def statuses():
        found = dict(await base())
        if on:
            found["my_browser"] = dataclasses.replace(
                found["my_browser"], enabled=True, effective="on"
            )
        return found

    return statuses


class Turn:
    def __init__(self, fake: FakeBackend, *, on: bool = True, session_factory=None) -> None:
        self.fake = fake
        self.audit = RecordingAudit()
        self.events: list[dict[str, Any]] = []
        self.kit = ComputerToolkit(fake, cancel_flag=cancel.is_cancelled)
        g = gate(on)
        self.executor = ConnectorToolExecutor(
            session_factory=session_factory, capability_gate=g, computer_toolkit=self.kit
        )
        self.runtime = AgentRuntime(
            config=settings,
            permission_engine=RuntimePermissionAdapter(capability_gate=g),
            tool_executor=self.executor,
            audit_service=self.audit,
            approval_store=InMemoryApprovalStore(),
        )
        self.model = Script()

    async def run(self, *steps, user_id: str = U1, unattended: Optional[UnattendedRun] = None):
        self.model = Script(*steps)
        from tests.conftest import use_provider

        use_provider(self.runtime, self.model)

        async def sink(event: dict[str, Any]) -> None:
            self.events.append(event)

        return await self.runtime.chat(
            messages=[{"role": "user", "content": "Clear my Amazon cart."}],
            tools=TOOLS,
            user_id=user_id,
            event_sink=sink,
            **({"unattended": unattended, "task_id": "unattended:r1"} if unattended else {}),
        )

    def rows(self, event: str) -> list[dict[str, Any]]:
        return [e for e in self.audit.entries if e.get("tool") == ACT and e["event"] == event]


async def refs(nodes=None) -> dict[str, str]:
    """The refs the runtime's first outline hands out (a twin desktop)."""
    twin = ComputerToolkit(chrome_desktop(nodes), cancel_flag=lambda uid: False)
    seen = await twin.execute("observe", {"action": "outline"}, user_id=U1, browser=CHROME)
    return {
        "delete": ref(seen, '"Delete"'),
        "gift": ref(seen, '"This is a gift"'),
    }


# ── no card for a normal step ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_step_in_the_owners_browser_runs_in_the_same_turn_without_a_card(tab):
    r = await refs()
    turn = Turn(chrome_desktop())
    response = await turn.run(
        OBSERVE,
        call("a1", ACT, action="click", ref=r["delete"]),
        call("a2", ACT, action="scroll", direction="down"),
        call("a3", ACT, action="open_url", url="https://www.opentable.com/"),
        DONE,
    )
    assert response.pending_approvals == []
    assert response.content == "Done."
    assert turn.fake.events[:2] == [("click", "delete", False), ("scroll", "down", 5)]
    assert ["/usr/bin/open", "-a", CHROME, "https://www.opentable.com/"] in tab.calls
    executed = turn.rows("tool_executed")
    assert len(executed) == 3 and all(r["approval"] == "my_browser" for r in executed)


# ── what keeps its card ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_sensitive_site_keeps_a_card_for_every_step(tab):
    tab.url = "https://secure.chase.com/accounts"
    turn = Turn(chrome_desktop())
    response = await turn.run(OBSERVE, call("a1", ACT, action="scroll", direction="down"))
    assert len(response.pending_approvals) == 1
    assert turn.fake.events == []


@pytest.mark.asyncio
async def test_the_switch_off_keeps_todays_card_for_every_act(tab):
    r = await refs()
    tab.calls.clear()
    turn = Turn(chrome_desktop(), on=False)
    response = await turn.run(OBSERVE, call("a1", ACT, action="click", ref=r["delete"]))
    assert len(response.pending_approvals) == 1
    assert turn.fake.events == [] and tab.calls == []


@pytest.mark.asyncio
async def test_an_order_step_stops_at_one_checkout_card_with_the_total(tab, session_factory):
    user_id = await owner(session_factory)
    r = await refs()
    turn = Turn(chrome_desktop(cart_page("$23.18")), session_factory=session_factory)
    response = await turn.run(
        OBSERVE,
        call("a1", ACT, action="click", ref=r["gift"]),
        # The click re-read the page, so its refs are new.
        lambda: call("a2", ACT, action="click", ref=named(turn.kit, user_id, "Place your order")),
        user_id=user_id,
    )
    assert turn.fake.events == [("click", "gift", False)]
    [card] = response.pending_approvals
    page = card.arguments["_screen"]["web"]
    assert page["host"] == "www.amazon.com" and page["checkout"]["amount_usd"] == "23.18"
    assert page["checkout"]["items"] == ["Kindle Paperwhite $149.99"], card.reason


def bound(arguments, browser=CHROME, host="www.example.com", title="Example", target=None, **page):
    screen = {
        "app": browser,
        "outline": "x",
        "web": {"browser": browser, "host": host, "title": title, **page},
    }
    if target is not None:
        screen["target"] = {"role": "button", "name": target}
    return {**arguments, "_screen": screen}


def test_sends_downloads_shortcuts_and_unknown_targets_keep_their_card():
    click = {"action": "click", "ref": "d1"}
    assert covers(bound(click, target="Add to cart"))
    assert not covers(bound(click, host="x.com", target="Post"))
    assert covers(bound(click, host="x.com", target="Search"))
    assert not covers(bound(click, host="mail.yahoo.com", target="Archive"))  # sign-in account
    assert not covers(bound(click, title="Slack | general", target="Send now"))
    assert not covers(bound({"action": "type", "text": "hi\n"}, host="www.reddit.com"))
    assert covers(bound({"action": "type", "text": "sushi"}, host="www.reddit.com"))
    assert not covers(bound({"action": "key", "keys": "enter"}, host="discord.com"))
    assert covers(bound({"action": "key", "keys": "enter"}))
    assert not covers(bound(click, target="Download invoice"))
    assert not covers(bound(click, target="Upload a photo"))
    assert not covers(bound({"action": "key", "keys": "cmd+w"}))
    assert not covers(bound({"action": "key", "keys": "cmd+s"}))
    assert not covers(bound({"action": "click", "x": 10, "y": 10}))
    assert not covers(bound(click, target=""))
    assert not covers(bound(click, target="Pay", checkout={"total": "$5.00"}))
    assert not covers(bound(click, browser="Calendar", target="Today"))
    assert not covers(bound(click, host="", target="Next"))  # address unknown
    assert not covers(bound(click, title="Crawler AI - Approvals", target="Approve"))
    assert not covers({"action": "click", "ref": "d1"})  # not bound: no card skipped


# ── the spending limit and the purchase rows ────────────────────────────────


async def owner(session_factory, admin: bool = True) -> str:
    async with session_factory() as session:
        user = User(
            email=f"o{uuid.uuid4().hex[:6]}@example.com", hashed_password="x", is_admin=admin
        )
        session.add(user)
        await session.commit()
        return str(user.id)


def named(toolkit, user_id, name):
    """The ref of the control called *name* in the latest outline."""
    return next(k for k, n in toolkit._snapshot(user_id).refs.items() if n.name == name)


async def order_card(toolkit, glue, user_id):
    await toolkit.execute("observe", {"action": "outline"}, user_id=user_id, browser=CHROME)
    place = named(toolkit, user_id, "Place your order")
    return await glue.bind({"action": "click", "ref": place}, user_id)


@pytest.mark.asyncio
async def test_an_order_over_the_daily_limit_gets_no_card(tab, session_factory):
    user_id = await owner(session_factory)
    fake = chrome_desktop(cart_page("$20.00"))
    toolkit = ComputerToolkit(fake, cancel_flag=lambda uid: False)
    glue = MyBrowserDesktop(toolkit, capability_gate=gate(), session_factory=session_factory)
    first = await order_card(toolkit, glue, user_id)
    assert first["_screen"]["web"]["checkout"]["amount_usd"] == "20.00"
    placed = await glue.execute("act", first, user_id, True)
    assert placed["ok"], placed
    second = await order_card(toolkit, glue, user_id)
    placed = await glue.execute("act", second, user_id, True)
    assert placed["ok"], placed
    # $40 spent; the next $20 would pass the $50 daily limit.
    third = await order_card(toolkit, glue, user_id)
    assert third["refused"] and third["rule"] == "over_daily_cap"
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(AuditLog.action).where(AuditLog.connector_name == "purchases")
                )
            )
            .scalars()
            .all()
        )
    assert list(rows) == ["purchase_approved", "purchase_completed"] * 2
    from services.tools.browser.checkout.ledger import PurchaseLedger

    assert await PurchaseLedger(session_factory).spent_last_24h(user_id) == Decimal("40.00")


@pytest.mark.asyncio
async def test_an_order_over_the_per_purchase_limit_or_with_no_total_gets_no_card(
    tab, session_factory
):
    user_id = await owner(session_factory)
    toolkit = ComputerToolkit(chrome_desktop(cart_page("$30.00")), cancel_flag=lambda uid: False)
    glue = MyBrowserDesktop(toolkit, capability_gate=gate(), session_factory=session_factory)
    assert (await order_card(toolkit, glue, user_id))["rule"] == "over_cap"
    toolkit = ComputerToolkit(chrome_desktop(cart_page("€20,00")), cancel_flag=lambda uid: False)
    glue = MyBrowserDesktop(toolkit, capability_gate=gate(), session_factory=session_factory)
    assert (await order_card(toolkit, glue, user_id))["rule"] == "purchase_total_unknown"


@pytest.mark.asyncio
async def test_only_the_owner_acts_in_the_owners_browser(tab, session_factory):
    guest = await owner(session_factory, admin=False)
    toolkit = ComputerToolkit(chrome_desktop(), cancel_flag=lambda uid: False)
    glue = MyBrowserDesktop(toolkit, capability_gate=gate(), session_factory=session_factory)
    assert await glue.browser_for(guest) is None
    assert await glue.browser_for(await owner(session_factory)) == CHROME
    refused = await glue.bind({"action": "open_url", "url": "https://www.amazon.com"}, guest)
    assert refused["rule"] == "my_browser_off"


@pytest.mark.asyncio
async def test_a_step_in_another_of_the_owners_browsers_counts_as_their_browser(
    tab, session_factory, monkeypatch
):
    """The owner chose Arc and said "using my chrome browser": the step's own
    browser is theirs too, so its steps do not all ask."""
    monkeypatch.setattr(my_browser, "default_app", lambda: "Arc")
    user_id = await owner(session_factory)
    fake = chrome_desktop()
    toolkit = ComputerToolkit(fake, cancel_flag=lambda uid: False)
    glue = MyBrowserDesktop(toolkit, capability_gate=gate(), session_factory=session_factory)
    # Chrome is in front: reading it, and every step after, is in Chrome.
    assert await glue.browser_for(user_id, {"action": "outline"}, observing=True) == CHROME
    seen = await glue.execute("observe", {"action": "outline"}, user_id, False)
    assert seen["ok"] and "amazon.com" in str(seen), seen
    bound = await glue.bind({"action": "click", "ref": ref(seen, '"Delete"')}, user_id)
    assert bound["_screen"]["web"]["browser"] == CHROME and covers(bound)
    # An app named to open decides for that step; no browser means the chosen one.
    assert await glue.browser_for(user_id, {"action": "open_app", "app": "Arc"}) == "Arc"
    assert await glue.browser_for(user_id, {"action": "open_app", "app": "Calendar"}) == "Arc"
    fake.front = "Calendar"
    assert await glue.browser_for(user_id, {"action": "outline"}, observing=True) == "Arc"
    # Off, or not the owner: no browser at all, whatever is in front.
    off = MyBrowserDesktop(toolkit, capability_gate=gate(False), session_factory=session_factory)
    assert await off.browser_for(user_id, {"action": "open_app", "app": CHROME}) is None


# ── never unattended ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unattended_runs_never_use_the_owners_browser(tab):
    r = await refs()
    turn = Turn(chrome_desktop())
    run = UnattendedRun(
        label="Cart",
        origin="schedule:1",
        reads=frozenset({"desktop.observe"}),
        writes=frozenset({ACT}),
        trusted_text="Clear my Amazon cart.",
    )
    response = await turn.run(
        OBSERVE, call("a1", ACT, action="click", ref=r["delete"]), unattended=run
    )
    assert turn.fake.events == [] and response.pending_approvals == []
    assert {b.policy for b in response.blocked_actions} == {UNATTENDED_FENCE_POLICY}


@pytest.mark.asyncio
async def test_open_url_with_the_switch_off_is_refused_without_a_card(tab):
    turn = Turn(chrome_desktop(), on=False)
    response = await turn.run(
        call("a1", ACT, action="open_url", url="https://www.amazon.com/"), DONE
    )
    assert response.pending_approvals == []
    assert [b.policy for b in response.blocked_actions] == ["computer_rule"]
    assert "Use my browser" in response.blocked_actions[0].reason
    assert not any(c[0] == "/usr/bin/open" for c in tab.calls)


def test_a_webmail_inbox_writes_with_no_card_but_sending_and_risky_clicks_ask():
    click = {"action": "click", "ref": "d1"}
    gmail = {"host": "mail.google.com", "title": "Inbox - Gmail"}
    assert covers(bound(click, target="Compose", **gmail))
    assert covers(bound(click, target="To recipients", **gmail))
    assert covers(bound({"action": "type", "text": "Hey Rafi,\n\nHere it is."}, **gmail))
    assert covers(bound({"action": "key", "keys": "enter"}, **gmail))
    assert covers(
        bound({"action": "open_url", "url": "https://mail.google.com/mail/u/0/#inbox"}, **gmail)
    )
    assert covers(bound({"action": "scroll"}, **gmail))
    # Attaching sends nothing: the file waits in the owner's own draft for
    # Send, the one step that asks. "Go to folder" only opens a box for a path.
    assert covers(bound(click, target="Attach files", **gmail))
    assert covers(bound({"action": "key", "keys": "cmd+shift+g"}, **gmail))
    assert not covers(bound(click, host="www.example.com", target="Attach files"))
    assert not covers(bound(click, target="Download all attachments", **gmail))
    for risky in (
        "Send",
        "Send (⌘Enter)",
        "Delete",
        "Archive",
        "Forward",
        "Settings",
        "Report spam",
        "Discard draft",
        "Move to",
        "Labels",
        "Mark as read",
        "Create filter",
    ):
        assert not covers(bound(click, target=risky, **gmail)), risky
    assert not covers(bound({"action": "key", "keys": "cmd+enter"}, **gmail))
    assert not covers(
        bound(
            {"action": "open_url", "url": "https://mail.google.com/mail/u/0/#settings/filters"},
            **gmail,
        )
    )
    # Sign-in and account pages still ask for every step.
    assert not covers(bound(click, host="accounts.google.com", target="Next"))
    assert not covers(bound(click, host="myaccount.google.com", target="Security"))
    assert not covers(bound(click, host="www.chase.com", target="Statements"))
