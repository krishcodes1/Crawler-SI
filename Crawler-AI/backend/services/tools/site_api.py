"""Implements the site_api.discover built-in tool: reverse-api-engineer
(github.com/kalil0321/reverse-api-engineer) finds the JSON API a website's own
pages call, so Crawler can read that data with web.fetch_page.

Why it exists: many sites draw their data with JavaScript, so web.fetch_page
reads an empty shell while the site's own API answers in plain JSON.
reverse-api-engineer opens the site in a browser, records the traffic and
writes a client with notes on each endpoint. Crawler returns those notes and
NEVER runs the client: code a model wrote after reading an untrusted site is
not executed. The endpoints are read with web.fetch_page, behind the same SSRF
check, DNS pinning, site rules and untrusted-content fence as any page. This
does not get past bot checks, CAPTCHAs or sign-in walls, and a site the owner
marked Blocked is refused before the card (services/site_rules/check.py).

Security:
- EXECUTE and always_confirm: every run waits for the owner's card. The
  unattended fence never offers the family (services/automation/fence.py).
- The start URL must be public http(s) (core.network_security.check_ssrf).
- Only the reverse-api-engineer binary runs, through create_subprocess_exec
  (never a shell), with options written --name=value so a value the model
  wrote is never read as another option.
- --headless always: a separate browser, never the owner's signed-in Chrome.
- A scrubbed environment: Crawler's own secrets (database URL, encryption and
  provider keys) never reach the tool's agent, which reads untrusted pages.
- It runs in an empty temporary folder; its notes are clipped, and the
  runtime fences and taint-tracks them like any tool result.

ponytail: the start URL is checked, the pages its browser goes on to open are
not (it is not behind Crawler's egress proxy, services/tools/browser/
egress_proxy.py). Route its browser through that proxy if this leaves the
owner's own Mac.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import shutil
import tempfile
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

import structlog

from services.tools.text_budget import clip_as_shown

logger = structlog.get_logger(__name__)

RAE_NAME = "reverse-api-engineer"
# ponytail: one fixed ceiling; a capture plus engineering run takes minutes.
RUN_TIMEOUT_S = 600.0
MAX_URL_CHARS = 2000
MAX_GOAL_CHARS = 500
# The notes as shown to the model; under the runtime's site_api budget.
MAX_NOTES_CHARS = 12000
_ERR_CHARS = 300
# reverse-api-engineer asks its model through the owner's Claude Code sign-in. When that has
# lapsed its result only says "Agent analysis produced no result"; the reason is in its log
# (seen 2026-12-18: "Failed to authenticate: OAuth session expired and could not be refreshed";
# the claude command itself said "Invalid API key · Please run /login"). Only the sign-in's own
# words: the log also holds what the agent read, and a site that answers a probe with
# "Invalid API key" is not a lapsed sign-in.
_SIGN_IN = re.compile(rb"Failed to authenticate|OAuth session expired|Please run /login")
_SIGN_IN_ERROR = (
    "reverse-api-engineer could not sign in to its AI model, so nothing was looked up. The owner "
    "can fix this in Terminal: run `claude`, type /login and sign in. Then ask again."
)
# All the tool needs: where programs are, the owner's home (its own config and
# model sign-in) and the locale. Nothing of Crawler's own environment.
_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR")

Spawn = Callable[..., Awaitable[Any]]


def find_binary() -> Optional[str]:
    """reverse-api-engineer on PATH, else where ``uv tool install`` puts it."""
    found = shutil.which(RAE_NAME)
    if found:
        return found
    local = os.path.expanduser(os.path.join("~", ".local", "bin", RAE_NAME))
    return local if os.access(local, os.X_OK) else None


def _error(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


# Where node and npx usually live, after the PATH Crawler itself has. The desktop app starts
# Crawler with the bare system PATH, and reverse-api-engineer's browser tooling needs both: on
# 2026-12-18 its own check answered "node not found in PATH" there, so no run could start.
# ponytail: fixed folders; an nvm or asdf install is not found. Add its bin folder when needed.
_EXTRA_PATH = ("/usr/local/bin", "/opt/homebrew/bin", "~/.local/bin", "~/.volta/bin")


def _env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_KEYS if k in os.environ}
    extra = (os.path.expanduser(p) for p in _EXTRA_PATH)
    env["PATH"] = os.pathsep.join(p for p in (env.get("PATH", ""), *extra) if p)
    return env


def _last_json(stdout: bytes) -> Optional[dict[str, Any]]:
    """The one JSON document ``agent --json`` prints, read from its last line."""
    for line in reversed(stdout.decode("utf-8", errors="replace").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                value = json.loads(line)
                return value if isinstance(value, dict) else None
    return None


def _read_notes(script_path: str) -> Optional[str]:
    """The README written beside the client, else the client itself (its
    docstrings and URLs are the notes then). None when neither can be read."""
    folder = os.path.dirname(script_path)
    for path in (os.path.join(folder, "README.md"), script_path):
        with contextlib.suppress(OSError):
            with open(path, encoding="utf-8", errors="replace") as handle:
                return handle.read(MAX_NOTES_CHARS * 2)
    return None


async def url_problem(url: Any) -> Optional[str]:
    """Why *url* may not be a start URL (not public http(s)), or None."""
    from core.network_security import check_ssrf

    if not isinstance(url, str) or not url.strip() or len(url) > MAX_URL_CHARS or "\x00" in url:
        return f"'url' must be a web address of at most {MAX_URL_CHARS} characters."
    if urlsplit(url.strip()).scheme not in ("http", "https"):
        return "'url' must start with http:// or https://."
    result = await asyncio.to_thread(check_ssrf, url.strip())
    if not result.safe:
        return "That address is not a public website, so Crawler will not open it."
    return None


class SiteApiToolkit:
    """Runs reverse-api-engineer. *spawn* stands in for
    ``asyncio.create_subprocess_exec`` and *binary* for ``find_binary`` in tests."""

    def __init__(
        self,
        spawn: Optional[Spawn] = None,
        binary: Callable[[], Optional[str]] = find_binary,
    ) -> None:
        self._spawn = spawn
        self._binary = binary

    async def execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action != "discover":
            return _error(f"Unknown site_api action '{action}'.")
        params = params or {}
        try:
            inspect.signature(self.discover).bind(**params)
        except TypeError as exc:
            return _error(f"Invalid arguments for site_api.discover: {exc}")
        try:
            return await self.discover(**params)
        except Exception as exc:  # last resort: never raise into the agent loop
            logger.warning("site_api_failed", error_type=type(exc).__name__)
            return _error("site_api.discover failed.")

    async def discover(self, url: str, goal: str) -> dict[str, Any]:
        problem = await url_problem(url)
        if problem is None and (
            not isinstance(goal, str) or not goal.strip() or len(goal) > MAX_GOAL_CHARS or "\x00" in goal
        ):
            problem = f"'goal' must say what data to get, in at most {MAX_GOAL_CHARS} characters."
        if problem:
            return _error(problem)
        binary = self._binary()
        if not binary:
            return _error(
                "reverse-api-engineer is not installed on this computer. The owner can install it "
                "with: uv tool install reverse-api-engineer"
            )

        argv = [binary, "agent", f"--prompt={goal.strip()}", f"--url={url.strip()}", "--json", "--headless"]
        spawn = self._spawn or asyncio.create_subprocess_exec
        with tempfile.TemporaryDirectory(prefix="crawler-site-api-") as tmp:
            proc = await spawn(
                *argv,
                cwd=tmp,
                env=_env(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(), RUN_TIMEOUT_S)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
                return _error(
                    f"reverse-api-engineer did not finish within {int(RUN_TIMEOUT_S // 60)} "
                    "minutes, so it was stopped."
                )
            payload = _last_json(out or b"")
            if payload is None:
                return _error(f"reverse-api-engineer gave no result (exit code {proc.returncode}).")
            script = payload.get("script_path")
            if payload.get("status") != "ok" or not isinstance(script, str):
                if _SIGN_IN.search(err or b""):
                    return _error(_SIGN_IN_ERROR)
                detail = str(payload.get("error") or "")[:_ERR_CHARS]
                return _error(f"reverse-api-engineer could not find the site's API. {detail}".strip())
            # Read before the temporary folder goes: the copy may be in it.
            notes = _read_notes(script)
            kept = not os.path.realpath(script).startswith(os.path.realpath(tmp) + os.sep)
        if notes is None:
            return _error("reverse-api-engineer finished, but its notes could not be read.")
        shown = clip_as_shown(notes, MAX_NOTES_CHARS)
        return {
            "ok": True,
            "run_id": payload.get("run_id"),
            # reverse-api-engineer also keeps every run in ~/.reverse-api/runs.
            "client_path": script if kept else None,
            "notes": shown,
            "truncated": shown != notes,
            "next": (
                "Read the JSON endpoints these notes name with web.fetch_page (GET only). "
                "Never run the client script."
            ),
        }
