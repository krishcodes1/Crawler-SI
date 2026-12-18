"""Tests for service_keys.save_from_clipboard ("Have Crawler get it" on Security ->
Service keys) and for hiding key-shaped text from Crawler's view of the screen:
a copied key is saved encrypted through the Settings Save path (its test, its
audit row) and the clipboard is emptied; the result, the logs and the audit row
carry at most the last four characters; a clipboard without that service's key
is refused without echo and left alone; only the owner can save; the tool is
offered only to the owner with "Control this computer" on, asks under every
tier and is never given to an unattended run; a key on screen reaches the model
as [API key hidden].

Why it exists: the whole point of the tool is that an API key goes from the
provider's page to Crawler's encrypted store without the model, a log line or
the chat ever holding it. A fake stands in for pbpaste and pbcopy: the real
clipboard is never read or written, and every key tester is scripted.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from typing import Any, Optional

import pytest
import structlog
from sqlalchemy import select, update

from api.routes import security_keys as key_routes
from core.config import SERVICE_KEY_FIELDS, settings
from models.audit import AuditLog
from models.installation import Installation
from models.user import User
from services import action_text
from services.agent.tool_registry import (
    ConnectorToolExecutor,
    RuntimePermissionAdapter,
    build_tools,
)
from services.automation.fence import build_fence, classify_tool
from services.installation import InstallationService
from services.reputation import keys as key_registry
from services.reputation.keys import KEY_HIDDEN, KeyTestResult, hide_service_keys
from services.tools import service_keys as service_keys_module
from services.tools.computer.backend_fake import FakeApp, FakeBackend, FakeWindow, make_node
from services.tools.service_keys import PBCOPY, PBPASTE, ServiceKeysToolkit
from tests.conftest import make_user
from tests.test_computer_control_wiring import _gate, backend_ready, toolkit  # noqa: F401
from tests.test_unattended_fence import run_with

TOOL = "service_keys.save_from_clipboard"
# Built by concatenation so no secret scanner ever sees a literal key.
VT_KEY = "0123456789abcdef" * 3 + "fedcba9876543210"
HIBP_KEY = "a1b2c3d4" * 4
GOOGLE_KEY = "AIza" + "FAKEfake" * 4 + "000"


class FakeClipboard:
    """Stands in for asyncio.create_subprocess_exec running pbpaste / pbcopy."""

    def __init__(self, text: bytes = b"") -> None:
        self.text = text
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def argv(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls]

    async def __call__(self, *argv: str, **kwargs: Any) -> Any:
        self.calls.append((list(argv), kwargs))
        clipboard = self

        class Proc:
            returncode: Optional[int] = None

            async def communicate(self, data: Optional[bytes] = None) -> tuple[bytes, bytes]:
                self.returncode = 0
                if argv[0] == PBCOPY:
                    clipboard.text = data or b""
                    return b"", b""
                return clipboard.text, b""

            def kill(self) -> None:
                pass

            async def wait(self) -> int:
                return 0

        return Proc()


class ScriptedTesters:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.answers: dict[str, KeyTestResult] = {}

    def for_service(self, name: str):
        async def tester(key: str) -> KeyTestResult:
            self.calls.append((name, key))
            return self.answers.get(name, KeyTestResult(True, "The service accepted the key."))

        return tester


@pytest.fixture
def testers(monkeypatch) -> ScriptedTesters:
    scripted = ScriptedTesters()
    specs = {
        spec.name: dataclasses.replace(spec, tester=scripted.for_service(spec.name))
        for spec in key_registry.service_key_specs()
    }
    monkeypatch.setattr(key_routes, "spec_for", specs.get)
    for attr in SERVICE_KEY_FIELDS.values():
        monkeypatch.setattr(settings, attr, None, raising=False)
    key_routes._reset_rate_limits()
    yield scripted
    key_routes._reset_rate_limits()


async def _owner(session_factory) -> User:
    user, _ = await make_user(session_factory, "owner@example.com")
    async with session_factory() as session:
        await session.execute(update(User).where(User.id == user.id).values(is_admin=True))
        await session.commit()
    return user


async def _audit(session_factory) -> list[AuditLog]:
    async with session_factory() as s:
        query = select(AuditLog).where(AuditLog.action == "service_key_updated")
        return list((await s.execute(query)).scalars())


def _kit(session_factory, clipboard: FakeClipboard, platform: str = "darwin"):
    installation = InstallationService(session_factory)
    kit = ServiceKeysToolkit(installation, session_factory, spawn=clipboard, platform=platform)
    return kit, installation


# ── saving ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_copied_key_is_saved_encrypted_and_the_clipboard_is_emptied(
    session_factory, testers, monkeypatch
):
    owner = await _owner(session_factory)
    clipboard = FakeClipboard(f"  {VT_KEY}\n".encode())
    kit, installation = _kit(session_factory, clipboard)
    with structlog.testing.capture_logs() as logs:
        for module in (key_routes, service_keys_module):
            monkeypatch.setattr(module, "logger", structlog.get_logger(module.__name__))
        result = await kit.execute("save_from_clipboard", {"service": "virustotal"}, str(owner.id))

    assert result == {
        "ok": True,
        "saved": True,
        "service": "virustotal",
        "ends_with": VT_KEY[-4:],
        "test": "The service accepted the key.",
    }
    # The service's own test ran on the key, then it was stored, encrypted.
    assert testers.calls == [("virustotal", VT_KEY)]
    assert await installation.service_key("virustotal") == VT_KEY
    async with session_factory() as s:
        blob = (await s.execute(select(Installation.security_service_keys))).scalar_one()
    assert blob and VT_KEY.encode() not in blob
    [row] = await _audit(session_factory)
    assert (row.user_id, row.endpoint, row.request_data) == (
        owner.id,
        "/api/security/keys/virustotal",
        {"service": "virustotal", "key_stored": True},
    )
    # Read with pbpaste, emptied with pbcopy, never through a shell.
    assert clipboard.argv() == [[PBPASTE], [PBCOPY]] and clipboard.text == b""
    assert all("shell" not in kwargs for _, kwargs in clipboard.calls)
    assert {e["event"] for e in logs} >= {"security_key_saved", "service_key_from_clipboard"}
    for entry in logs:
        assert VT_KEY not in repr(entry)


@pytest.mark.asyncio
async def test_a_clipboard_without_that_services_key_is_refused_and_left_alone(
    session_factory, testers
):
    owner = await _owner(session_factory)
    for held in (b"my notes, not a key", GOOGLE_KEY.encode(), HIBP_KEY.encode(), b""):
        clipboard = FakeClipboard(held)
        kit, installation = _kit(session_factory, clipboard)
        result = await kit.execute("save_from_clipboard", {"service": "virustotal"}, str(owner.id))
        assert result == {
            "ok": False,
            "error": "The clipboard doesn't hold a VirusTotal key. Copy the key first.",
        }
        assert clipboard.argv() == [[PBPASTE]] and clipboard.text == held
    assert testers.calls == [] and await _audit(session_factory) == []


@pytest.mark.asyncio
async def test_a_key_the_service_refuses_is_not_saved_and_its_sentence_never_quotes_it(
    session_factory, testers
):
    owner = await _owner(session_factory)
    testers.answers["hibp"] = KeyTestResult(False, f"Have I Been Pwned refused {HIBP_KEY}.")
    clipboard = FakeClipboard(HIBP_KEY.encode())
    kit, installation = _kit(session_factory, clipboard)
    result = await kit.execute("save_from_clipboard", {"service": "hibp"}, str(owner.id))
    assert result == {
        "ok": False,
        "error": "Have I Been Pwned key not saved: Have I Been Pwned refused [redacted].",
    }
    assert await installation.service_key("hibp") is None
    # The copied key does not linger on the clipboard either way.
    assert clipboard.text == b""


@pytest.mark.asyncio
async def test_only_the_owner_can_save(session_factory, testers):
    await _owner(session_factory)
    member, _ = await make_user(session_factory, "member@example.com")
    for user_id in (str(member.id), str(uuid.uuid4()), "not-a-user"):
        clipboard = FakeClipboard(VT_KEY.encode())
        kit, installation = _kit(session_factory, clipboard)
        result = await kit.execute("save_from_clipboard", {"service": "virustotal"}, user_id)
        assert result == {"ok": False, "error": "Only the owner of this install can save service keys."}
        assert clipboard.calls == []
    assert await installation.service_key("virustotal") is None


@pytest.mark.asyncio
async def test_bad_arguments_another_platform_and_an_unwired_toolkit_read_nothing(
    session_factory, testers
):
    owner = await _owner(session_factory)
    clipboard = FakeClipboard(VT_KEY.encode())
    kit, _ = _kit(session_factory, clipboard, platform="win32")
    uid = str(owner.id)
    assert (await kit.execute("save_from_clipboard", {"service": "virustotal"}, uid))[
        "error"
    ] == "Reading the clipboard works on macOS only."
    assert (await kit.execute("save_from_clipboard", {"service": "nope"}, uid))["ok"] is False
    assert (await kit.execute("save_from_clipboard", {"service": "hibp", "key": "x"}, uid))[
        "ok"
    ] is False
    assert (await kit.execute("paste", {}, uid))["ok"] is False
    unwired = await ServiceKeysToolkit(spawn=clipboard).execute(
        "save_from_clipboard", {"service": "virustotal"}, uid
    )
    assert unwired["ok"] is False
    assert clipboard.calls == []


@pytest.mark.asyncio
async def test_a_clipboard_that_hangs_is_given_up_on(session_factory, testers, monkeypatch):
    owner = await _owner(session_factory)
    monkeypatch.setattr(service_keys_module, "CLIPBOARD_TIMEOUT_S", 0.05)
    killed: list[bool] = []

    async def hang(*argv: str, **kwargs: Any) -> Any:
        class Proc:
            returncode = None

            async def communicate(self, data=None):
                await asyncio.sleep(3600)

            def kill(self) -> None:
                killed.append(True)

            async def wait(self) -> int:
                return 0

        return Proc()

    kit = ServiceKeysToolkit(InstallationService(session_factory), session_factory, spawn=hang, platform="darwin")
    result = await kit.execute("save_from_clipboard", {"service": "virustotal"}, str(owner.id))
    assert result == {"ok": False, "error": "The clipboard did not answer in time."}
    assert killed == [True]


# ── offer, approval, fence, card ─────────────────────────────────────────────


def _offered(**kwargs: Any) -> dict[str, Any]:
    return {t.name: t for t in build_tools([], **kwargs)}


def test_offered_only_to_the_owner_with_computer_control_on_and_always_behind_a_card():
    on = frozenset({"computer_control", "low_risk_actions"})
    for tier in ("user_confirm", "low_risk", "auto_approve"):
        tool = _offered(is_admin=True, user_default_tier=tier, enabled_capabilities=on)[TOOL]
        assert tool.permission_tier == "approval", tier
    assert TOOL not in _offered(is_admin=False, enabled_capabilities=on)
    assert TOOL not in _offered(is_admin=True, enabled_capabilities=frozenset({"screen"}))


@pytest.mark.asyncio
async def test_the_executor_saves_only_after_the_card_and_with_computer_control_on(
    session_factory, testers, backend_ready  # noqa: F811
):
    owner = await _owner(session_factory)
    clipboard = FakeClipboard(VT_KEY.encode())
    kit, installation = _kit(session_factory, clipboard)
    args = {"service": "virustotal"}
    adapter = RuntimePermissionAdapter(capability_gate=_gate("computer_control"))
    assert await adapter.check(str(owner.id), TOOL, args) == "requires_approval"

    off = ConnectorToolExecutor(capability_gate=_gate(), service_keys_toolkit=kit)
    assert (await off.execute(TOOL, args, str(owner.id), approved=True))["capability"] == (
        "computer_control"
    )
    ex = ConnectorToolExecutor(capability_gate=_gate("computer_control"), service_keys_toolkit=kit)
    for kwargs in ({}, {"approval": "low_risk_grant"}, {"approval": "tier"}):
        refused = await ex.execute(TOOL, {**args, "user_confirmed": True}, str(owner.id), **kwargs)
        assert refused["ok"] is False
    assert clipboard.calls == []
    saved = await ex.execute(TOOL, args, str(owner.id), approved=True)
    assert saved["saved"] is True and saved["ends_with"] == VT_KEY[-4:]
    assert await installation.service_key("virustotal") == VT_KEY


def test_never_given_to_an_unattended_run():
    assert classify_tool(TOOL) is None
    everything = build_tools(
        [], is_admin=True, enabled_capabilities=frozenset({"computer_control"})
    )
    assert TOOL in {t.name for t in everything}
    fenced, missing = build_fence(everything, run_with(writes=(TOOL,)))
    assert TOOL not in {t.name for t in fenced} and TOOL in missing


def test_the_card_says_which_key_is_saved():
    assert (
        action_text.approval_sentence(TOOL, {"service": "virustotal"})
        == "Save the key you copied as your VirusTotal key"
    )


# ── hiding keys from the model's view of the screen ─────────────────────────


def test_key_shapes_are_hidden_and_everything_else_is_kept():
    sha1 = "da39a3ee5e6b4b0d3255bfef95601890afd80709"  # 40 hex: a commit, not a key
    sha512 = "ab" * 64
    image = "data:image/png;base64," + GOOGLE_KEY * 3
    result = {
        "outline": [f'- text "{GOOGLE_KEY}" [ref=d1]', f"- text field value=\"{VT_KEY}\" [ref=d2]"],
        "text": f"API key: {HIBP_KEY}. Commit {sha1}, digest {sha512}.",
        "image": image,
        "pair": (VT_KEY, 3),
    }
    hidden = hide_service_keys(result)
    assert hidden == {
        "outline": [f'- text "{KEY_HIDDEN}" [ref=d1]', f"- text field value=\"{KEY_HIDDEN}\" [ref=d2]"],
        "text": f"API key: {KEY_HIDDEN}. Commit {sha1}, digest {sha512}.",
        "image": image,
        "pair": (KEY_HIDDEN, 3),
    }


@pytest.mark.asyncio
async def test_a_key_on_screen_reaches_the_model_hidden(backend_ready):  # noqa: F811
    fake = FakeBackend(
        [
            FakeApp(
                "Google Chrome",
                7,
                [
                    FakeWindow(
                        "API key - VirusTotal",
                        (
                            make_node("text", VT_KEY, handle="key"),
                            make_node("button", "Copy API key", handle="copy"),
                        ),
                    )
                ],
            )
        ],
        frontmost="Google Chrome",
    )
    ex = ConnectorToolExecutor(capability_gate=_gate("computer_control"), computer_toolkit=toolkit(fake))
    result = await ex.execute("desktop.observe", {"action": "outline"}, "user-1")
    assert result["ok"] is True
    shown = repr(result)
    assert VT_KEY not in shown and KEY_HIDDEN in shown and "Copy API key" in shown


def test_the_playbook_is_in_the_prompt_only_while_the_tool_is_offered():
    from services.agent.runtime import SERVICE_KEYS_TOOL, AgentRuntime

    assert SERVICE_KEYS_TOOL == TOOL
    with_tool = AgentRuntime._with_system_prompt([], service_keys=True)[0]["content"]
    without = AgentRuntime._with_system_prompt([])[0]["content"]
    assert "<service_keys>" in with_tool and TOOL in with_tool
    assert "<service_keys>" not in without
    assert "Never subscribe, turn on billing or pay." in with_tool


def test_the_cards_labels_match_the_key_rows():
    assert action_text._SERVICE_KEY_LABELS == {
        spec.name: spec.label for spec in key_registry.service_key_specs()
    }
