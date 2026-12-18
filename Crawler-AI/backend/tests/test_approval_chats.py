"""Tests for keeping Crawler out of the chat apps the owner approves cards in:
while any approval card waits, desktop input into the Telegram and Slack apps
(and a window titled like them) and browser clicks and typing on Telegram's and
Slack's web pages are refused with one fixed sentence; reading stays allowed,
nothing changes once no card waits, and a pending lookup that fails refuses.

Why it exists: an Approve tap in Telegram or Slack comes from the owner's own
account, so a prompt-injected click there would approve a card as if the owner
had. Runs on the in-memory fake desktop and fake browser pages; nothing touches
a real screen, browser, Telegram or Slack.
"""

from __future__ import annotations

import re

import pytest

from services.agent import approval_chats
from services.tools.browser import snapshot as snap
from services.tools.browser.act import BrowserActToolkit
from services.tools.browser.actions import BrowserReadToolkit
from services.tools.browser.pagememory import PageMemory
from services.tools.computer import rules
from services.tools.computer.backend_fake import FakeApp, FakeBackend, FakeWindow, make_node
from services.tools.computer.toolkit import ComputerToolkit
from tests.test_browser_read import FakeGuard, FakeHandoff, FakeSession, FakeSessions

U1 = "u1"


class Lookup:
    """The approval store's ``list_pending`` as the toolkits are handed it:
    the cards waiting for each call, or an error."""

    def __init__(self, cards=(), *, fails: bool = False) -> None:
        self.cards = list(cards)
        self.fails = fails
        self.asked: list[str] = []

    async def __call__(self, user_id: str):
        self.asked.append(user_id)
        if self.fails:
            raise RuntimeError("database is down")
        return self.cards


WAITING = Lookup(["a card"])


def assert_refused(result, chat: str) -> None:
    assert result["ok"] is False and result.get("refused") is True, result
    assert result["rule"] == approval_chats.RULE == "approval_waiting", result
    assert result["error"] == (
        f"I can't click or type in {chat} while an approval is waiting, "
        "so an approval can only come from you."
    )


# ── which apps, windows and sites count ─────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "chat"),
    [
        ("Telegram", "Telegram"),
        ("Telegram Desktop", "Telegram"),
        ("Telegram.exe", "Telegram"),
        ("ru.keepcoder.Telegram", "Telegram"),
        ("org.telegram.desktop", "Telegram"),
        ("Slack", "Slack"),
        ("slack.exe", "Slack"),
        ("com.tinyspeck.slackmacgap", "Slack"),
        ("Calendar", None),
        ("Safari", None),
        ("Messages", None),
        ("", None),
    ],
)
def test_chat_apps_by_every_name_they_are_reported_under(name, chat):
    assert rules.chat_app(name) == chat


@pytest.mark.parametrize(
    ("title", "chat"),
    [
        ("Telegram Web", "Telegram"),
        ("general (Channel) - Acme - Slack", "Slack"),
        ("Inbox - Gmail", None),
        ("Slackline gear - Shop", None),
        ("", None),
    ],
)
def test_chat_windows_by_their_title(title, chat):
    assert rules.chat_window(title) == chat


@pytest.mark.parametrize(
    ("url", "chat"),
    [
        ("https://web.telegram.org/k/#@crawler_bot", "Telegram"),
        ("https://web.telegram.org", "Telegram"),
        ("https://WEB.Telegram.org./a/", "Telegram"),
        ("https://app.slack.com/client/T01/D02", "Slack"),
        ("https://acme.slack.com/messages", "Slack"),
        ("https://acme.enterprise.slack.com/", "Slack"),
        ("https://slack.com/signin", "Slack"),
        ("https://slack.com.evil.example/client", None),
        ("https://web.telegram.org.evil.example/k/", None),
        ("https://evilslack.com/", None),
        ("https://notslack.com/", None),
        ("https://example.com/?next=https://app.slack.com", None),
        ("https://slack.com@evil.example/", None),
        ("about:blank", None),
        ("not a url", None),
    ],
)
def test_chat_sites_match_the_domain_and_its_subdomains_only(url, chat):
    assert approval_chats.chat_site(url) == chat


@pytest.mark.asyncio
async def test_a_lookup_that_fails_or_is_missing_counts_as_a_card_waiting():
    assert await approval_chats.waiting(Lookup(), U1) is False
    assert await approval_chats.waiting(Lookup(["card"]), U1) is True
    assert await approval_chats.waiting(Lookup(fails=True), U1) is True
    assert await approval_chats.waiting(None, U1) is True


# ── desktop ─────────────────────────────────────────────────────────────────


def desktop(front: str, title: str = "Chats") -> FakeBackend:
    return FakeBackend(
        [
            FakeApp(
                front,
                301,
                [
                    FakeWindow(
                        title,
                        (
                            make_node("button", "Approve", handle="approve"),
                            make_node("text field", "Message", handle="message"),
                        ),
                    )
                ],
            ),
        ],
        frontmost=front,
        focused="message",
    )


async def looked_at(fake: FakeBackend, lookup) -> tuple[ComputerToolkit, str]:
    kit = ComputerToolkit(fake, cancel_flag=lambda uid: False, pending_approvals=lookup)
    seen = await kit.execute("observe", {"action": "outline"}, user_id=U1)
    assert seen["ok"], seen
    line = next(line for line in seen["outline"] if '"Approve"' in line)
    return kit, re.search(r"\[ref=(d\d+)\]", line).group(1)


INPUTS = [
    lambda ref: {"action": "click", "ref": ref},
    lambda ref: {"action": "double_click", "ref": ref},
    lambda ref: {"action": "click", "x": 10, "y": 10},
    lambda ref: {"action": "type", "text": "/approve"},
    lambda ref: {"action": "key", "keys": "enter"},
    lambda ref: {"action": "scroll", "direction": "down"},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("app, chat", [("Telegram", "Telegram"), ("Slack", "Slack")])
@pytest.mark.parametrize("make", INPUTS)
async def test_input_into_a_chat_app_is_refused_while_a_card_waits(app, chat, make):
    fake = desktop(app)
    kit, ref = await looked_at(fake, WAITING)
    result = await kit.execute("act", make(ref), user_id=U1)
    assert_refused(result, chat)
    assert fake.events == []


@pytest.mark.asyncio
async def test_a_browser_window_showing_telegram_web_is_refused_too():
    fake = desktop("Safari", title="Telegram Web")
    kit, ref = await looked_at(fake, WAITING)
    result = await kit.execute("act", {"action": "click", "ref": ref}, user_id=U1)
    assert_refused(result, "Telegram")
    assert fake.events == []


@pytest.mark.asyncio
async def test_a_tab_switched_to_slack_after_the_look_is_refused_at_the_live_check():
    fake = desktop("Safari", title="Weather")
    kit, ref = await looked_at(fake, WAITING)
    fake.apps["Safari"].windows[0].title = "general (Channel) - Acme - Slack"
    result = await kit.execute("act", {"action": "click", "ref": ref}, user_id=U1)
    assert_refused(result, "Slack")
    assert fake.events == []


@pytest.mark.asyncio
async def test_input_into_a_chat_app_runs_when_no_card_waits():
    fake = desktop("Telegram")
    lookup = Lookup()
    kit, ref = await looked_at(fake, lookup)
    result = await kit.execute("act", {"action": "click", "ref": ref}, user_id=U1)
    assert result["ok"] is True, result
    assert fake.events == [("click", "approve", False)]
    assert lookup.asked == [U1]


@pytest.mark.asyncio
async def test_reading_a_chat_app_stays_allowed_while_a_card_waits():
    fake = desktop("Telegram")
    kit, _ = await looked_at(fake, WAITING)
    for action in ("outline", "apps", "windows"):
        result = await kit.execute("observe", {"action": action}, user_id=U1)
        assert result["ok"] is True, result
    assert fake.events == []


@pytest.mark.asyncio
async def test_a_pending_lookup_that_fails_refuses():
    fake = desktop("Slack")
    kit, ref = await looked_at(fake, Lookup(fails=True))
    result = await kit.execute("act", {"action": "click", "ref": ref}, user_id=U1)
    assert_refused(result, "Slack")
    assert fake.events == []


@pytest.mark.asyncio
async def test_other_apps_are_untouched_while_a_card_waits():
    fake = desktop("Calendar", title="September 2026")
    kit, ref = await looked_at(fake, WAITING)
    result = await kit.execute("act", {"action": "click", "ref": ref}, user_id=U1)
    assert result["ok"] is True, result
    assert fake.events == [("click", "approve", False)]


@pytest.mark.asyncio
async def test_an_approved_act_elsewhere_still_runs_after_an_approve_tap_in_telegram():
    """The tap itself puts Telegram in front; the act's own app comes back
    and runs, even with another card still waiting."""
    fake = FakeBackend(
        [
            FakeApp("Calendar", 201, [FakeWindow("September 2026", (make_node("button", "Next", handle="next"),))]),
            FakeApp("Telegram", 202, [FakeWindow("Chats", (make_node("button", "Approve"),))]),
        ],
        frontmost="Calendar",
    )
    kit, _ = await looked_at_calendar(fake)
    fake.front = "Telegram"
    bound = kit.bind({"action": "click", "ref": _ref_of_next(kit)}, user_id=U1)
    result = await kit.execute("act", bound, user_id=U1, approved=True)
    assert result["ok"] is True, result
    assert fake.events == [("focus_window", "Calendar", 0), ("click", "next", False)]


async def looked_at_calendar(fake):
    kit = ComputerToolkit(fake, cancel_flag=lambda uid: False, pending_approvals=WAITING)
    seen = await kit.execute("observe", {"action": "outline"}, user_id=U1)
    assert seen["ok"], seen
    return kit, seen


def _ref_of_next(kit: ComputerToolkit) -> str:
    snapshot = kit._snapshot(U1)
    return next(ref for ref, node in snapshot.refs.items() if node.name == "Next")


@pytest.mark.asyncio
async def test_opening_or_switching_to_a_chat_app_is_not_input():
    fake = desktop("Calendar", title="September 2026")
    fake.apps["Telegram"] = FakeApp("Telegram", 302, [FakeWindow("Chats", ())])
    kit, _ = await looked_at(fake, WAITING)
    result = await kit.execute("act", {"action": "focus_window", "app": "Telegram"}, user_id=U1)
    assert result["ok"] is True, result


# ── browser ─────────────────────────────────────────────────────────────────


class ChatPage:
    def __init__(self, url: str) -> None:
        self.url = url


class PageSession(FakeSession):
    def __init__(self, url: str) -> None:
        super().__init__()
        self.pending = None
        self._page = ChatPage(url)

    async def page(self):
        return self._page


def act_kit(url: str, lookup):
    sessions, memory = FakeSessions(), PageMemory()
    sessions.session = PageSession(url)
    memory.remember(
        U1,
        url=url,
        outline_lines=['- button "Approve" [ref=e1]', '- textbox "Message" [ref=e2]'],
        facts=snap.PageFacts(secret_fields={}),
    )
    kit = BrowserActToolkit(
        sessions,
        guard=FakeGuard(),
        handoff=FakeHandoff(),
        memory=memory,
        cancel_flag=lambda user_id: False,
        pending_approvals=lookup,
    )
    return kit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "chat"),
    [
        ("https://web.telegram.org/k/#@crawler_bot", "Telegram"),
        ("https://app.slack.com/client/T01/D02", "Slack"),
    ],
)
@pytest.mark.parametrize(
    "action, params",
    [("click", {"ref": "e1"}), ("fill", {"ref": "e2", "text": "/approve"}), ("press", {"key": "Enter"})],
)
async def test_browser_act_on_a_chat_site_is_refused_while_a_card_waits(url, chat, action, params):
    kit = act_kit(url, WAITING)
    result = await kit.execute(action, dict(params), user_id=U1, task_id="t1", approved=False)
    assert_refused(result, chat)
    assert result["reason"] == result["error"]


@pytest.mark.asyncio
async def test_browser_act_on_a_chat_site_goes_on_when_no_card_waits():
    lookup = Lookup()
    kit = act_kit("https://app.slack.com/client/T01/D02", lookup)
    result = await kit.execute("click", {"ref": "e1"}, user_id=U1, task_id="t1", approved=False)
    # Past the rule: the fake page cannot be acted on, so the act fails later.
    assert result.get("rule") != approval_chats.RULE, result
    assert lookup.asked == [U1]


@pytest.mark.asyncio
async def test_browser_act_with_a_failing_lookup_is_refused():
    kit = act_kit("https://web.telegram.org/k/", Lookup(fails=True))
    result = await kit.execute("click", {"ref": "e1"}, user_id=U1, task_id="t1", approved=False)
    assert_refused(result, "Telegram")


@pytest.mark.asyncio
async def test_browser_act_on_a_lookalike_host_is_not_asked_about():
    lookup = Lookup(["a card"])
    kit = act_kit("https://slack.com.evil.example/client", lookup)
    result = await kit.execute("click", {"ref": "e1"}, user_id=U1, task_id="t1", approved=False)
    assert result.get("rule") != approval_chats.RULE, result
    assert lookup.asked == []


def read_kit(url: str, lookup):
    sessions = FakeSessions()
    sessions.session = PageSession(url)
    return BrowserReadToolkit(
        sessions, guard=FakeGuard(), handoff=FakeHandoff(), pending_approvals=lookup
    )


@pytest.mark.asyncio
async def test_a_read_click_on_a_chat_site_is_refused_while_a_card_waits():
    kit = read_kit("https://web.telegram.org/k/", WAITING)
    result = await kit.execute("click", {"ref": "e1"}, user_id=U1, task_id="t1")
    assert_refused(result, "Telegram")


@pytest.mark.asyncio
async def test_a_read_click_on_a_chat_site_goes_on_when_no_card_waits():
    lookup = Lookup()
    kit = read_kit("https://acme.slack.com/messages", lookup)
    result = await kit.execute("click", {"ref": "e1"}, user_id=U1, task_id="t1")
    assert result.get("rule") != approval_chats.RULE, result
    assert lookup.asked == [U1]
