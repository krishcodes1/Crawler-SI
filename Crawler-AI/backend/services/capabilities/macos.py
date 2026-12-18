"""Calls CoreGraphics through ctypes to check or request the macOS Screen
Recording and Event Posting permissions and to open their Settings pane.

Why it exists: The screen capability's probe needs a prompt-free permission
check, and so does computer control's for Event Posting (the synthetic clicks
and key presses the Mac backend posts need it, apart from Accessibility:
without it screenshots and reading work while clicks silently do nothing).
Isolating the ctypes calls here lets every function return None off macOS
instead of crashing.

ctypes shims over CoreGraphics for the Screen Recording and Event Posting
permissions.

Every function returns None (or False) when not on macOS or when the
framework cannot be loaded, so callers degrade to "unknown" instead of
crashing on Linux CI or inside a container.

Also the two first-run setup checks with no framework behind them
(api/routes/setup.py): Full Disk Access, tested by opening Messages'
database read-only (macOS has no API that answers it), and the names of
the apps in /Applications, which the setup chat mentions (names only:
never history, cookies or passwords).
"""

from __future__ import annotations

import ctypes
import functools
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional

SETTINGS_URL_PREFIX = "x-apple.systempreferences:"
SCREEN_SETTINGS_URL = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
)
# Reading Messages (the text autopilot) is the one thing Full Disk Access is for.
MESSAGES_DB = Path.home() / "Library" / "Messages" / "chat.db"
_APP_FOLDERS = (Path("/Applications"), Path.home() / "Applications")
_CORE_GRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
# Absolute, so a PATH entry ahead of /usr/bin can never stand in for it.
_OPEN = "/usr/bin/open"


@functools.lru_cache(maxsize=1)
def _core_graphics() -> Optional[ctypes.CDLL]:
    # Loaded once per process: the probe runs on every uncached report.
    if sys.platform != "darwin":
        return None
    try:
        return ctypes.cdll.LoadLibrary(_CORE_GRAPHICS)
    except OSError:
        return None


def _bool_function(name: str):
    cg = _core_graphics()
    if cg is None:
        return None
    try:
        fn = getattr(cg, name)
    except AttributeError:  # macOS < 10.15 has no TCC gate for this
        return None
    fn.argtypes = []
    fn.restype = ctypes.c_bool
    return fn


def screen_capture_preflight() -> Optional[bool]:
    """Whether this process may capture the screen (no prompt shown)."""
    fn = _bool_function("CGPreflightScreenCaptureAccess")
    return None if fn is None else bool(fn())


def screen_capture_request() -> Optional[bool]:
    """Ask macOS to show the Screen Recording prompt (once per binary)."""
    fn = _bool_function("CGRequestScreenCaptureAccess")
    return None if fn is None else bool(fn())


def post_event_preflight() -> Optional[bool]:
    """Whether this process may post synthetic input events (Event Posting;
    no prompt shown). None off macOS or before 10.15, which has no such
    gate."""
    fn = _bool_function("CGPreflightPostEventAccess")
    return None if fn is None else bool(fn())


def post_event_request() -> Optional[bool]:
    """Ask macOS to show the Event Posting prompt (once per binary); it
    sends the person to Privacy & Security, Accessibility."""
    fn = _bool_function("CGRequestPostEventAccess")
    return None if fn is None else bool(fn())


def open_settings(url: str = SCREEN_SETTINGS_URL) -> bool:
    """Open System Settings on the pane the user has to toggle.

    Only System Settings deep links are accepted (ValueError otherwise):
    ``open`` launches whatever a URL or path names, so this must never
    become a way to open anything else. True when ``open`` succeeded.
    """
    if not url.startswith(SETTINGS_URL_PREFIX):
        raise ValueError(f"not a System Settings URL: {url!r}")
    if sys.platform != "darwin":
        return False
    try:
        proc = subprocess.run([_OPEN, url], check=False, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def full_disk_access(path: Path = MESSAGES_DB) -> Optional[bool]:
    """Whether this process may read Messages' database (Full Disk Access).

    Opens it read-only and closes it at once; nothing is read. None off
    macOS or when there is no database to try (Messages never used)."""
    if sys.platform != "darwin":
        return None
    try:
        with open(path, "rb"):
            return True
    except PermissionError:
        return False
    except OSError:
        return None


def installed_apps(folders: Iterable[Path] = _APP_FOLDERS) -> list[str]:
    """The names of the apps in *folders* ("Google Chrome", "Messages"):
    file names only, nothing inside an app is opened."""
    names: set[str] = set()
    for folder in folders:
        try:
            names.update(p.stem for p in folder.iterdir() if p.suffix == ".app")
        except OSError:
            continue
    return sorted(names, key=str.lower)
