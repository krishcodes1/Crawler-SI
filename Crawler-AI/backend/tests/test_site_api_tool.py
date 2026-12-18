"""Tests for site_api.discover (reverse-api-engineer): a private or non-web
start URL is refused before anything runs; the binary is started with
create_subprocess_exec, --name=value options, --headless and a scrubbed
environment; its notes come back clipped; a hung run is killed; the call needs
the approval card; the unattended fence never offers it; Blocked sites are
judged by the site-rules check; the capability needs the program installed.

Why it exists: the tool starts an agent that reads untrusted pages, so each of
these rules decides what that agent can reach. A fake spawn stands in for the
binary: nothing ever runs.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

import core.network_security as netsec
from services.agent.tool_registry import CONNECTOR_CATALOG
from services.automation.fence import NEVER_TYPES
from services.capabilities import site_api as site_api_capability
from services.capabilities.base import ReportContext
from services.site_rules.check import SiteRulesCallCheck
from services.tools import site_api
from services.tools.site_api import SiteApiToolkit
from tests.test_shortcuts_tool import FakeProc

URL = "https://jobs.example.com/search"
GOAL = "every open job with title and city"


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    def check(url: str) -> netsec.SSRFCheckResult:
        private = "127.0.0.1" in url or "localhost" in url or "169.254" in url
        if private:
            return netsec.SSRFCheckResult(safe=False, reason="private")
        return netsec.SSRFCheckResult(safe=True, resolved_ips=("93.184.216.34",))

    monkeypatch.setattr(netsec, "check_ssrf", check)
    monkeypatch.setenv("SECRET_KEY", "crawler-secret")
    monkeypatch.setenv("DATABASE_URL", "postgresql://crawler")


class FakeRae:
    def __init__(self, tmp_path, *, payload: Any = None, hang: bool = False) -> None:
        self.calls: list[tuple[tuple, dict]] = []
        folder = tmp_path / "run"
        folder.mkdir()
        (folder / "api_client.py").write_text("import httpx\n")
        (folder / "README.md").write_text("GET https://jobs.example.com/api/jobs?city=NYC\n" * 2000)
        default = {"status": "ok", "run_id": "r1", "script_path": str(folder / "api_client.py")}
        out = json.dumps(default if payload is None else payload).encode()
        self.proc = FakeProc(out=b"log line\n" + out + b"\n", hang=hang)

    async def __call__(self, *argv, **kwargs):
        self.calls.append((argv, kwargs))
        return self.proc


def kit(fake) -> SiteApiToolkit:
    return SiteApiToolkit(spawn=fake, binary=lambda: "/opt/rae/bin/reverse-api-engineer")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8080/", "file:///etc/passwd", "ftp://example.com", "", "x" * 3000]
)
async def test_bad_start_url_runs_nothing(tmp_path, url):
    fake = FakeRae(tmp_path)
    result = await kit(fake).execute("discover", {"url": url, "goal": GOAL})
    assert result["ok"] is False
    assert fake.calls == []


@pytest.mark.asyncio
async def test_runs_the_binary_safely_and_returns_clipped_notes(tmp_path):
    fake = FakeRae(tmp_path)
    goal = "--output-dir=/etc"  # a value that looks like an option stays a value
    result = await kit(fake).execute("discover", {"url": URL, "goal": goal})

    assert result["ok"] is True
    (argv, kwargs), = fake.calls
    assert argv == (
        "/opt/rae/bin/reverse-api-engineer",
        "agent",
        f"--prompt={goal}",
        f"--url={URL}",
        "--json",
        "--headless",
    )
    assert "SECRET_KEY" not in kwargs["env"] and "DATABASE_URL" not in kwargs["env"]
    # The desktop app's bare PATH has no node: the usual places for it are added after it.
    path = kwargs["env"]["PATH"].split(os.pathsep)
    assert path[0] == os.environ["PATH"].split(os.pathsep)[0]
    assert {"/usr/local/bin", "/opt/homebrew/bin", os.path.expanduser("~/.local/bin")} <= set(path)
    assert not os.path.exists(kwargs["cwd"])  # its temporary folder is gone
    assert len(result["notes"]) <= site_api.MAX_NOTES_CHARS and result["truncated"] is True
    assert result["client_path"].endswith("api_client.py")
    assert "Never run" in result["next"]


@pytest.mark.asyncio
async def test_a_failed_run_says_so(tmp_path):
    fake = FakeRae(tmp_path, payload={"status": "error", "error": "capture failed", "script_path": None})
    result = await kit(fake).execute("discover", {"url": URL, "goal": GOAL})
    assert result == {"ok": False, "error": "reverse-api-engineer could not find the site's API. capture failed"}


@pytest.mark.asyncio
async def test_a_lapsed_sign_in_is_named_not_reported_as_no_api(tmp_path):
    fake = FakeRae(tmp_path, payload={"status": "error", "error": "Agent analysis produced no result."})
    fake.proc.err = b" ! error: Failed to authenticate: OAuth session expired and could not be \nrefreshed\n"
    result = await kit(fake).execute("discover", {"url": URL, "goal": GOAL})
    assert not result["ok"] and "/login" in result["error"] and "no result" not in result["error"]
    # What the agent read off a site is in the same log: a site's own key error is not the sign-in.
    (other := tmp_path / "other").mkdir()
    fake = FakeRae(other, payload={"status": "error", "error": "Agent analysis produced no result."})
    fake.proc.err = b'GET /api/jobs -> 401 {"error": "Invalid API key"}\n'
    result = await kit(fake).execute("discover", {"url": URL, "goal": GOAL})
    assert not result["ok"] and "/login" not in result["error"] and "no result" in result["error"]


@pytest.mark.asyncio
async def test_a_hung_run_is_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(site_api, "RUN_TIMEOUT_S", 0.01)
    fake = FakeRae(tmp_path, hang=True)
    result = await kit(fake).execute("discover", {"url": URL, "goal": GOAL})
    assert result["ok"] is False and fake.proc.killed is True


@pytest.mark.asyncio
async def test_not_installed_runs_nothing(tmp_path):
    fake = FakeRae(tmp_path)
    toolkit = SiteApiToolkit(spawn=fake, binary=lambda: None)
    result = await toolkit.execute("discover", {"url": URL, "goal": GOAL})
    assert result["ok"] is False and "uv tool install" in result["error"]
    assert fake.calls == []


def test_every_run_needs_a_card_and_never_runs_unattended():
    (spec,) = CONNECTOR_CATALOG["site_api"]
    assert spec.action == "discover" and spec.always_confirm is True
    assert "site_api" in NEVER_TYPES


def test_site_rules_judge_its_url():
    assert "site_api.discover" in SiteRulesCallCheck.TOOLS


def test_capability_needs_the_program_and_no_container():
    ctx: dict[str, Any] = {
        "in_container": False,
        "platform": "darwin",
        "telegram_configured": False,
        "browser_installed": False,
    }
    assert site_api_capability.availability(ReportContext(**ctx)).available is False
    assert site_api_capability.availability(ReportContext(**ctx, site_api_installed=True)).available is True
    ctx["in_container"] = True
    assert site_api_capability.availability(ReportContext(**ctx, site_api_installed=True)).available is False
    assert site_api_capability.CAPABILITY.default_enabled is False
