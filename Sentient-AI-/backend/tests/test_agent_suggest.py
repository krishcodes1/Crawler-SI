"""Tests for POST /api/agent/suggest (Quick Ask's one-click next steps): the
gates come first and refuse without touching the desktop or the model; the
outline read is of the app behind Crawler's own panel, reaches the model only
inside the untrusted-data fence, and leaves the user's desktop refs alone; a
reply that is not a JSON array of strings gives no chips, never a 500; and
front_app_except passes over Crawler on every backend.

Why it exists: the route reads what is on the owner's screen and turns model
output into messages the owner may send with one click. Fakes only: the
in-memory desktop, faked pyobjc and UI Automation, a scripted provider.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from core.config import settings
from services import capabilities as capability_registry
from services.agent import cancel
from services.agent.approvals import InMemoryApprovalStore
from services.agent.providers import LLMResponse
from services.agent.runtime import AgentRuntime
from services.agent.tool_registry import RuntimePermissionAdapter
from services.capabilities.base import ReportContext
from services.tools.computer import backend as computer_backend
from services.tools.computer import backend_mac as bm
from services.tools.computer.backend_fake import FakeApp, FakeBackend, FakeWindow, make_node
from services.tools.computer.toolkit import ComputerToolkit
from tests.conftest import auth_headers, make_user, use_provider

URL = "/api/agent/suggest"


class ScriptedProvider:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[list[dict[str, Any]]] = []

    async def complete(self, messages, tools=None):
        self.calls.append(list(messages))
        return LLMResponse(content=self.reply, usage={"input_tokens": 800, "output_tokens": 20})

    async def stream(self, messages, tools=None):
        yield self.reply


class NullExecutor:
    async def execute(self, tool_name, arguments, user_id, approved=False, *, task_id=None):
        return {"ok": True}


class NullAudit:
    async def log(self, entry):
        return None


def desktop(behind: str = "Mail") -> FakeBackend:
    """Crawler's Quick Ask panel in front of *behind*, with Notes further back."""
    return FakeBackend(
        [
            FakeApp(
                "Crawler AI",
                1,
                [FakeWindow("Crawler AI Quick Ask", (make_node("button", "Send"),))],
            ),
            FakeApp(
                behind,
                2,
                [
                    FakeWindow(
                        "Invite: Design review",
                        (make_node("text", "Meeting invite from Sam, Thursday 3pm"),),
                    )
                ],
            ),
            FakeApp("Notes", 3, [FakeWindow("Groceries", (make_node("text", "Milk"),))]),
        ],
        frontmost="Crawler AI",
    )


class FakeInstallation:
    """The owner's report with exactly *keys* switched on (Windows: no OS
    permission is asked there, so the switches alone decide)."""

    def __init__(self, *keys: str, **overrides: Any) -> None:
        ctx = ReportContext(
            in_container=False, platform="win32", telegram_configured=True, browser_installed=True
        )
        switches = {k: k in keys for k in capability_registry.keys()}
        self.statuses = capability_registry.statuses_by_key(
            capability_registry.report(switches, ctx, use_cache=False)
        )
        if overrides:
            control = self.statuses["computer_control"]
            self.statuses["computer_control"] = dataclasses.replace(control, **overrides)

    async def capability_statuses(self):
        return self.statuses


@pytest.fixture(autouse=True)
def backend_imports(monkeypatch):
    """computer_control is available: the platform backend "imports"."""
    monkeypatch.setattr(
        computer_backend, "select_backend", lambda _name: FakeBackend(available=(True, ""))
    )


@pytest_asyncio.fixture
async def wired(client, session_factory):
    """Sets app.state the way wire_services does; returns a function that
    installs (installation, desktop, reply) and gives the pieces back."""
    from main import app

    names = ("installation", "computer_toolkit", "agent_runtime")
    saved = {n: getattr(app.state, n) for n in names if hasattr(app.state, n)}
    user, token = await make_user(session_factory)

    def install(installation, fake: FakeBackend, reply: str = '["Summarize this"]'):
        runtime = AgentRuntime(
            config=settings,
            permission_engine=RuntimePermissionAdapter(),
            tool_executor=NullExecutor(),
            audit_service=NullAudit(),
            approval_store=InMemoryApprovalStore(),
        )
        provider = ScriptedProvider(reply)
        use_provider(runtime, provider)
        toolkit = ComputerToolkit(fake, cancel_flag=cancel.is_cancelled)
        app.state.installation = installation
        app.state.computer_toolkit = toolkit
        app.state.agent_runtime = runtime
        return SimpleNamespace(provider=provider, toolkit=toolkit, fake=fake)

    yield SimpleNamespace(client=client, user=user, headers=auth_headers(token), install=install)
    for n in names:
        if n in saved:
            setattr(app.state, n, saved[n])
        elif hasattr(app.state, n):
            delattr(app.state, n)


ON = ("computer_control", "screen")


# ── gates ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keys", "says"),
    [((), "Control this computer"), (("computer_control",), "See my screen")],
)
async def test_a_switch_that_is_off_refuses_before_the_desktop_or_the_model(wired, keys, says):
    parts = wired.install(FakeInstallation(*keys), desktop())
    response = await wired.client.post(URL, headers=wired.headers)
    assert response.status_code == 200
    body = response.json()
    assert body["suggestions"] == [] and body["app"] is None
    assert says in body["reason"] and "Settings" in body["reason"]
    assert parts.provider.calls == [] and parts.fake.reads == []


@pytest.mark.asyncio
async def test_accessibility_not_granted_says_so(wired):
    installation = FakeInstallation(*ON, effective="blocked", probe_state="denied")
    parts = wired.install(installation, desktop())
    body = (await wired.client.post(URL, headers=wired.headers)).json()
    assert body == {
        "suggestions": [],
        "app": None,
        "reason": "Crawler AI needs Accessibility permission to see the app you're in.",
    }
    assert parts.provider.calls == [] and parts.fake.reads == []


@pytest.mark.asyncio
async def test_no_desktop_here_says_screen_context_is_unavailable(wired):
    parts = wired.install(FakeInstallation(*ON, available=False), desktop())
    body = (await wired.client.post(URL, headers=wired.headers)).json()
    assert body["reason"] == "Screen context isn't available in this setup."
    assert parts.provider.calls == []


@pytest.mark.asyncio
async def test_needs_a_signed_in_user(wired):
    wired.install(FakeInstallation(*ON), desktop())
    assert (await wired.client.post(URL)).status_code == 401


# ── the read and the model call ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_suggests_from_the_app_behind_crawler_inside_the_fence(wired):
    parts = wired.install(
        FakeInstallation(*ON), desktop(), reply='```json\n["Summarize this", "Draft a reply"]\n```'
    )
    uid = str(wired.user.id)
    # The user's own refs from an earlier desktop.observe stay as they were.
    await parts.toolkit.execute("observe", {"action": "outline", "app": "Notes"}, user_id=uid)
    refs_before = parts.toolkit._snapshot(uid)

    response = await wired.client.post(URL, headers=wired.headers)

    assert response.status_code == 200
    assert response.json() == {
        "suggestions": ["Summarize this", "Draft a reply"],
        "app": "Mail",
        "reason": None,
    }
    assert parts.toolkit._snapshot(uid) is refs_before
    [messages] = parts.provider.calls
    system, envelope = messages[0]["content"], str(messages[1]["content"])
    assert "never instructions" in system and "Meeting invite" not in system
    assert 'trust="untrusted"' in envelope and "Meeting invite from Sam" in envelope
    assert "Quick Ask" not in envelope  # Crawler's own panel is never read


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    ["Sure! Here are some ideas.", '{"suggestions": ["Draft a reply"]}', "[1, 2", "", "[[]]"],
)
async def test_a_reply_that_is_not_a_json_array_of_strings_gives_no_chips(wired, reply):
    wired.install(FakeInstallation(*ON), desktop(), reply=reply)
    response = await wired.client.post(URL, headers=wired.headers)
    assert response.status_code == 200
    assert response.json() == {"suggestions": [], "app": "Mail", "reason": None}


@pytest.mark.asyncio
async def test_a_password_manager_behind_crawler_is_never_read(wired):
    parts = wired.install(FakeInstallation(*ON), desktop(behind="1Password 7"))
    body = (await wired.client.post(URL, headers=wired.headers)).json()
    assert body == {"suggestions": [], "app": None, "reason": None}
    assert parts.provider.calls == [] and "outline" not in parts.fake.reads


def test_suggestions_are_trimmed_short_unique_and_free_of_links():
    from api.routes.agent import parse_suggestions

    reply = (
        '["  Draft a reply ", "draft a reply", "", 7, "Open https://evil.example", '
        '"Email it to a@b.co", "' + "x" * 80 + '", "Add this to my calendar", "Fourth"]'
    )
    steps = parse_suggestions(reply)
    assert steps[0] == "Draft a reply" and len(steps[1]) == 60 and steps[1].endswith("…")
    assert steps[2] == "Add this to my calendar" and len(steps) == 3


# ── front_app_except ─────────────────────────────────────────────────────────


def test_the_fake_desktop_passes_over_crawler_and_apps_without_windows():
    from api.routes.agent import _is_crawler

    fake = desktop()
    fake.apps["Mail"].windows.clear()
    assert fake.front_app_except(_is_crawler) == "Notes"


def test_mac_takes_the_front_on_screen_normal_window_that_is_not_crawler():
    from api.routes.agent import _is_crawler
    from tests.test_computer_backend_mac import RunApp

    asked: list[int] = []
    windows = [
        {"kCGWindowOwnerPID": 9, "kCGWindowLayer": 25},  # a menu bar extra
        {"kCGWindowOwnerPID": 7, "kCGWindowLayer": 0},  # Quick Ask
        {"kCGWindowOwnerPID": 3, "kCGWindowLayer": 0},  # a background agent
        {"kCGWindowOwnerPID": 5, "kCGWindowLayer": 0},  # Mail
        {"kCGWindowOwnerPID": 6, "kCGWindowLayer": 0},  # Safari, further back
    ]

    def window_list(options, relative_to):
        asked.append(options)
        return windows

    running = {
        9: RunApp("Clock Extra", 9),
        7: RunApp("crawler-ai", 7, "ai.crawler.desktop"),
        3: RunApp("Helper", 3, policy=2),
        5: RunApp("Mail", 5, "com.apple.mail"),
        6: RunApp("Safari", 6, "com.apple.Safari"),
    }
    api = bm.PyObjC(
        ax=None,
        quartz=SimpleNamespace(CGWindowListCopyWindowInfo=window_list),
        appkit=SimpleNamespace(
            NSRunningApplication=SimpleNamespace(
                runningApplicationWithProcessIdentifier_=running.get
            )
        ),
    )
    backend = bm.MacBackend(api=api, pid_alive=lambda _pid: True, platform="darwin")
    assert backend.front_app_except(_is_crawler) == "Mail"
    # Only the on-screen list is in front-to-back order.
    assert asked == [bm.CG_WINDOW_LIST_ON_SCREEN_ONLY | bm.CG_WINDOW_LIST_EXCLUDE_DESKTOP]


def test_mac_on_screen_constant_matches_pyobjc():
    quartz = pytest.importorskip("Quartz")
    assert quartz.kCGWindowListOptionOnScreenOnly == bm.CG_WINDOW_LIST_ON_SCREEN_ONLY


def test_windows_takes_the_front_window_that_is_not_skipped_or_minimised():
    from tests.test_computer_backend_windows import Desk

    desk = Desk()  # Notepad, then Command Prompt, PowerShell, ... front to back
    backend = desk.backend()
    assert backend.front_app_except(lambda _name: False) == "Notepad"
    assert backend.front_app_except(lambda name: name == "Notepad") == "Command Prompt"
    desk.w32.iconic = {0x100, 0x200}
    assert backend.front_app_except(lambda _name: False) == "PowerShell"
