"""Implements the shortcuts.* built-in tools: list the owner's Apple Shortcuts and
run one of them by its exact name.

Why it exists: Crawler has no shell or AppleScript tool on purpose. The owner's
own Shortcuts already act in Mac apps (Mail, Calendar, Notes, Messages,
Reminders, Music, Files), so macOS's ``/usr/bin/shortcuts`` is the safe bridge:
only that binary runs, through ``create_subprocess_exec`` (never a shell), and
the run's input and output travel through private temp files, never as argv
text.

``shortcuts.list`` is a READ. ``shortcuts.run`` is an EXECUTE that the executor
dispatches only after the owner approved its card (always_confirm, see
services/agent/tool_registry.py); the unattended fence never offers the family.
Every failure is ``{"ok": False, "error": ...}``: no exception escapes
``execute()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import tempfile
import time
from typing import Any, Awaitable, Callable, Optional

import structlog

from services.tools.text_budget import clip_as_shown

logger = structlog.get_logger(__name__)

# Absolute, so a PATH entry ahead of /usr/bin can never stand in for it.
SHORTCUTS_BIN = "/usr/bin/shortcuts"
MAX_LIST = 200
# The names list as shown to the model; under the runtime's shortcuts budget.
LIST_CHARS = 8000
LIST_TTL_S = 30.0
LIST_TIMEOUT_S = 15.0
RUN_TIMEOUT_S = 60.0
MAX_NAME_CHARS = 255
MAX_INPUT_CHARS = 20000
MAX_OUTPUT_CHARS = 8000
# Most bytes of a run's output file read to sniff and decode it.
_READ_BYTES = 256 * 1024
_ERR_CHARS = 300
_MAGIC = (
    (b"\x89PNG", "PNG image"),
    (b"\xff\xd8\xff", "JPEG image"),
    (b"GIF8", "GIF image"),
    (b"%PDF", "PDF document"),
    (b"PK\x03\x04", "ZIP archive"),
)

Spawn = Callable[..., Awaitable[Any]]


class ShortcutsError(Exception):
    """A failure whose message is safe to show the model."""


def _error(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": message, **extra}


def parse_list(stdout: bytes) -> list[str]:
    """The shortcut names in ``shortcuts list`` output: one per line, blank
    lines dropped, first occurrence kept."""
    lines = stdout.decode("utf-8", errors="replace").splitlines()
    return list(dict.fromkeys(line.strip() for line in lines if line.strip()))


def _text_problem(value: Any, field: str, limit: int) -> Optional[str]:
    if not isinstance(value, str):
        return f"'{field}' must be text."
    if "\x00" in value:
        return f"'{field}' must not contain null bytes."
    if len(value) > limit:
        return f"'{field}' is too long ({len(value)} characters; at most {limit})."
    return None


def _describe_output(path: str) -> dict[str, Any]:
    """A run's output file as a result: its text, capped, or only the type
    and size of anything that is not text."""
    if not os.path.exists(path):
        return {"output": "", "output_type": "none"}
    size = os.path.getsize(path)
    with open(path, "rb") as handle:
        head = handle.read(_READ_BYTES)
    for magic, kind in _MAGIC:
        if head.startswith(magic):
            return {"output_type": kind, "output_bytes": size}
    try:
        text = head.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A read cut inside a multibyte character is still text.
        if size <= _READ_BYTES or exc.start < len(head) - 3:
            return {"output_type": "binary", "output_bytes": size}
        text = head[: exc.start].decode("utf-8")
    if "\x00" in text:
        return {"output_type": "binary", "output_bytes": size}
    shown = clip_as_shown(text, MAX_OUTPUT_CHARS)
    return {
        "output": shown,
        "output_type": "text",
        "truncated": shown != text or size > _READ_BYTES,
    }


class ShortcutsToolkit:
    """Runs ``/usr/bin/shortcuts``. *spawn* stands in for
    ``asyncio.create_subprocess_exec`` in tests."""

    def __init__(
        self, spawn: Optional[Spawn] = None, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._spawn = spawn
        self._clock = clock
        self._cache: dict[str, tuple[float, list[str]]] = {}

    async def execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        """Run one ``shortcuts.*`` action. Unknown actions fail closed."""
        handlers: dict[str, Callable[..., Awaitable[dict[str, Any]]]] = {
            "list": self.list_shortcuts,
            "run": self.run,
        }
        handler = handlers.get(action)
        if handler is None:
            return _error(f"Unknown shortcuts action '{action}'.")
        params = params or {}
        try:
            inspect.signature(handler).bind(**params)
        except TypeError as exc:
            return _error(f"Invalid arguments for shortcuts.{action}: {exc}")
        try:
            return await handler(**params)
        except ShortcutsError as exc:
            return _error(str(exc))
        except Exception as exc:  # last resort: never raise into the agent loop
            logger.warning("shortcuts_action_failed", action=action, error_type=type(exc).__name__)
            return _error(f"shortcuts.{action} failed.")

    # -- the binary ------------------------------------------------------------

    async def _call(self, argv: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        spawn = self._spawn or asyncio.create_subprocess_exec
        try:
            proc = await spawn(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise ShortcutsError(
                "Apple Shortcuts is not available on this computer (it needs macOS 12 or later)."
            ) from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            # ponytail: kills the CLI only; an action the Shortcuts service
            # already started may still finish on its own.
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise ShortcutsError(
                f"Shortcuts did not finish within {int(timeout)} seconds, so it was stopped."
            )
        code = -1 if proc.returncode is None else proc.returncode
        return code, out or b"", err or b""

    async def _names(self, folder: Optional[str] = None) -> list[str]:
        key = folder or ""
        hit = self._cache.get(key)
        if hit is not None and self._clock() - hit[0] < LIST_TTL_S:
            return hit[1]
        argv = [SHORTCUTS_BIN, "list"] + (["--folder-name", folder] if folder else [])
        code, out, err = await self._call(argv, LIST_TIMEOUT_S)
        if code != 0:
            detail = err.decode("utf-8", errors="replace").strip()[:_ERR_CHARS]
            raise ShortcutsError(f"Could not list your shortcuts. {detail}".strip())
        names = parse_list(out)
        self._cache[key] = (self._clock(), names)
        return names

    # -- actions ---------------------------------------------------------------

    async def list_shortcuts(self, folder: Optional[str] = None) -> dict[str, Any]:
        if folder is not None:
            problem = _text_problem(folder, "folder", MAX_NAME_CHARS)
            if problem is None and folder.startswith("-"):
                problem = "'folder' must not start with '-'."
            if problem:
                return _error(problem)
        names = await self._names(folder or None)
        shown: list[str] = []
        used = 2
        for name in names[:MAX_LIST]:
            used += len(json.dumps(name, ensure_ascii=False)) + 2
            if used > LIST_CHARS:
                break
            shown.append(name)
        return {
            "ok": True,
            "shortcuts": shown,
            "count": len(names),
            "truncated": len(shown) < len(names),
        }

    async def precheck(self, params: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Why a shortcuts.run with *params* could never run (bad arguments,
        a name that is not one of the owner's shortcuts), or None. Runs
        nothing but ``shortcuts list``."""
        params = params or {}
        try:
            inspect.signature(self.run).bind(**params)
        except TypeError as exc:
            return _error(f"Invalid arguments for shortcuts.run: {exc}", rule="invalid_arguments")
        try:
            return await self._run_problem(params.get("name"), params.get("input"))
        except ShortcutsError as exc:
            return _error(str(exc), rule="shortcuts_unavailable")

    async def _run_problem(self, name: Any, input: Any) -> Optional[dict[str, Any]]:
        problem = _text_problem(name, "name", MAX_NAME_CHARS)
        if problem is None and input is not None:
            problem = _text_problem(input, "input", MAX_INPUT_CHARS)
        if problem is None and (not name.strip() or name.startswith("-")):
            problem = "'name' must be a shortcut's name from shortcuts.list."
        if problem:
            return _error(problem, rule="invalid_arguments")
        if name not in await self._names():
            return _error(
                f"There is no shortcut named exactly {json.dumps(name, ensure_ascii=False)}. "
                "Call shortcuts.list for the exact names.",
                rule="unknown_shortcut",
            )
        return None

    async def run(self, name: str, input: Optional[str] = None) -> dict[str, Any]:
        problem = await self._run_problem(name, input)
        if problem is not None:
            return problem
        with tempfile.TemporaryDirectory(prefix="crawler-shortcut-") as tmp:
            argv = [SHORTCUTS_BIN, "run", name]
            if input is not None:
                in_path = os.path.join(tmp, "input.txt")
                with open(in_path, "w", encoding="utf-8") as handle:
                    handle.write(input)
                argv += ["--input-path", in_path]
            out_path = os.path.join(tmp, "output")
            argv += ["--output-path", out_path]
            code, _out, err = await self._call(argv, RUN_TIMEOUT_S)
            if code != 0:
                detail = err.decode("utf-8", errors="replace").strip()[:_ERR_CHARS]
                return _error(f"The shortcut did not finish (exit code {code}). {detail}".strip())
            return {"ok": True, "shortcut": name, **_describe_output(out_path)}
