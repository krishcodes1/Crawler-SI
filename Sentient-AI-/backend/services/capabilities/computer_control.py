"""Declares the "computer_control" capability behind desktop.observe and
desktop.act, with its availability rule and its macOS Accessibility probe.

Why it exists: Letting the agent click and type in any app is the riskiest thing
Crawler can do, so it is off by default, native only (never in a container, not
on Linux in v1), and on macOS it needs the Accessibility grant; declaring those
facts here lets the registry, the wizard and the gates explain a refusal instead
of failing mid-action.

Control this computer: desktop.observe, desktop.act, and
service_keys.save_from_clipboard (the key desktop.act copied).

Availability: not in a container, macOS or Windows only, and the platform's
control backend must import (pyobjc on macOS, uiautomation on Windows). The
platform is the platform layer's name (``services.platform.current().name``,
carried in ``ReportContext.host_platform``), the same one ``wire_services``
selects the backend with, so the report and the wired toolkit agree. The
backend check is ``select_backend(name).available()`` unless one is injected
(``build_capability(backend_available=...)``); tests inject fakes and never
import an OS toolkit.
Probe: on macOS two permissions, each checked on its own without a prompt:
Accessibility (``AXIsProcessTrustedWithOptions``: reading apps and pressing
their controls) and Event Posting (``CGPreflightPostEventAccess``: the
synthetic clicks and key presses; without it reading works while clicks
silently do nothing). The detail names whichever is missing; both are
switched on in the Accessibility pane (macOS lists Event Posting there), and
the steps name the binary that needs them. Windows needs no grant; windows
running as administrator cannot be controlled (UIPI), which the probe detail
and ``desktop.observe`` say. Elsewhere there is nothing to check.

Registered in ``services.capabilities.REGISTRY``; the ``desktop`` catalog
entry carries ``observe`` and ``act``.
"""

from __future__ import annotations

import ctypes
import functools
import sys
from typing import Callable, Optional

from services.capabilities import macos
from services.capabilities.base import Availability, Capability, ProbeResult, ReportContext

ACCESSIBILITY_SETTINGS_URL = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
)
# macOS has no pane of its own for Event Posting: it lists the apps allowed
# to post input events under Accessibility.
EVENT_POSTING_SETTINGS_URL = ACCESSIBILITY_SETTINGS_URL
_APP_SERVICES = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
_CORE_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"

BackendCheck = Callable[[str], tuple[bool, str]]


# ── macOS Accessibility (ctypes, so no pyobjc is needed to ask) ─────────────


@functools.lru_cache(maxsize=2)
def _framework(path: str) -> Optional[ctypes.CDLL]:
    if sys.platform != "darwin":
        return None
    try:
        return ctypes.cdll.LoadLibrary(path)
    except OSError:
        return None


def accessibility_trusted() -> Optional[bool]:
    """Whether this process may control other apps (no prompt shown).
    None off macOS or when the framework cannot be asked."""
    lib = _framework(_APP_SERVICES)
    if lib is None:
        return None
    try:
        fn = lib.AXIsProcessTrustedWithOptions
    except AttributeError:
        return None
    fn.argtypes = [ctypes.c_void_p]
    fn.restype = ctypes.c_bool
    return bool(fn(None))


def accessibility_prompt() -> Optional[bool]:
    """Ask macOS to show its Accessibility prompt for this binary
    (``kAXTrustedCheckOptionPrompt``). None when it cannot be asked."""
    hs = _framework(_APP_SERVICES)
    cf = _framework(_CORE_FOUNDATION)
    if hs is None or cf is None:
        return None
    try:
        prompt_key = ctypes.c_void_p.in_dll(hs, "kAXTrustedCheckOptionPrompt")
        true_value = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue")
        key_callbacks = ctypes.addressof(ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryKeyCallBacks"))
        value_callbacks = ctypes.addressof(
            ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryValueCallBacks")
        )
        create = cf.CFDictionaryCreate
        release = cf.CFRelease
        check = hs.AXIsProcessTrustedWithOptions
    except (AttributeError, ValueError):
        return None
    create.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_long,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    create.restype = ctypes.c_void_p
    release.argtypes = [ctypes.c_void_p]
    release.restype = None
    check.argtypes = [ctypes.c_void_p]
    check.restype = ctypes.c_bool
    keys = (ctypes.c_void_p * 1)(prompt_key.value)
    values = (ctypes.c_void_p * 1)(true_value.value)
    options = create(None, keys, values, 1, key_callbacks, value_callbacks)
    if not options:
        return None
    try:
        return bool(check(options))
    finally:
        release(options)


def _open_accessibility_settings() -> None:
    macos.open_settings(ACCESSIBILITY_SETTINGS_URL)


def _default_backend_available(platform: str) -> tuple[bool, str]:
    # Imported here: the toolkit package is not needed to build a report
    # until this capability is actually asked about. Looked up on the
    # module at call time, so the test suite's guard (a stand-in for every
    # real backend) applies here too.
    from services.tools.computer import backend as computer_backend

    return computer_backend.select_backend(platform).available()


_LAYER_NAMES = {"darwin": "mac", "win32": "windows"}


def platform_of(ctx: ReportContext) -> str:
    """The platform layer's name for the host ("mac", "windows", "linux",
    "container"): the report's own when it carries one, else derived from
    ``sys.platform`` and the container marker (older or hand-built
    contexts)."""
    if ctx.host_platform:
        return ctx.host_platform
    if ctx.in_container:
        return "container"
    return _LAYER_NAMES.get(ctx.platform, "linux")


# ── capability ─────────────────────────────────────────────────────────────


def make_availability(
    backend_available: BackendCheck,
) -> Callable[[ReportContext], Availability]:
    def availability(ctx: ReportContext) -> Availability:
        platform = platform_of(ctx)
        if ctx.in_container or platform == "container":
            return Availability(
                False,
                "Not available in this environment (container). It works when Crawler runs "
                "directly on your Mac or PC.",
            )
        if platform not in ("mac", "windows"):
            return Availability(
                False, "Controlling the computer is supported on macOS and Windows only."
            )
        ok, reason = backend_available(platform)
        if not ok:
            return Availability(
                False, reason or "The control component for this system is not installed."
            )
        return Availability(True)

    return availability


def make_probe(
    trusted: Callable[[], Optional[bool]],
    post_events: Callable[[], Optional[bool]],
) -> Callable[[ReportContext], ProbeResult]:
    def probe(ctx: ReportContext) -> ProbeResult:
        platform = platform_of(ctx)
        if platform == "windows":
            return ProbeResult(
                "not_required",
                "Windows needs no permission. Windows that run as administrator cannot be "
                "controlled (Windows blocks it).",
            )
        if platform != "mac":
            return ProbeResult("not_required", "No permission to check on this platform.")
        accessibility = trusted()
        if accessibility is None:
            return ProbeResult("unknown", "Could not query the macOS Accessibility permission.")
        # None: macOS before 10.15, which has no Event Posting gate of its own.
        events = post_events()
        who = ctx.executable or "the Crawler process"
        missing = [
            name
            for name, granted in (("Accessibility", accessibility), ("Event Posting", events))
            if granted is False
        ]
        if not missing:
            both = " and Event Posting are" if events else " is"
            return ProbeResult("granted", f"Accessibility{both} granted to {who}.")
        detail = f"macOS has not granted {' or '.join(missing)} to {who}."
        where = "Open System Settings → Privacy & Security → Accessibility."
        if events is False:
            where = (
                "Open System Settings → Privacy & Security → Accessibility (macOS lists "
                "Event Posting there)."
            )
            if accessibility:
                detail += (
                    " Crawler can read apps, but its clicks and key presses would not reach "
                    "them. macOS lists Event Posting under Accessibility."
                )
        return ProbeResult(
            "denied",
            detail,
            fix_url=ACCESSIBILITY_SETTINGS_URL,
            fix_steps=(
                where,
                f"Turn on the switch for {who} (use + to add it if it is not listed; if Crawler "
                "was started from Terminal, that is the app to switch on).",
                "Restart Crawler.",
            ),
        )

    return probe


def make_request_access(
    prompt: Callable[[], Optional[bool]],
    request_post_events: Callable[[], Optional[bool]],
    open_settings: Callable[[], None],
) -> Callable[[], None]:
    def request_access() -> None:
        # Each shows its prompt only while its permission is missing.
        prompt()
        request_post_events()
        open_settings()

    return request_access


def build_capability(
    *,
    backend_available: Optional[BackendCheck] = None,
    trusted: Optional[Callable[[], Optional[bool]]] = None,
    prompt: Optional[Callable[[], Optional[bool]]] = None,
    open_settings: Optional[Callable[[], None]] = None,
    post_events: Optional[Callable[[], Optional[bool]]] = None,
    request_post_events: Optional[Callable[[], Optional[bool]]] = None,
) -> Capability:
    """The capability, with its OS checks injectable (tests pass fakes)."""
    return Capability(
        key="computer_control",
        label="Control this computer",
        description=(
            "Look at the apps on this computer and click, type, press keys and open apps in "
            "them, asking you to approve every action."
        ),
        # service_keys.save_from_clipboard saves the key desktop.act copied
        # ("Have Crawler get it"): it is only ever part of that flow.
        tools=("desktop.observe", "desktop.act", "service_keys.save_from_clipboard"),
        default_enabled=False,
        risk="high",
        when_denied=(
            "Controlling this computer is turned off. You can turn it on in "
            "Settings → Permissions."
        ),
        availability=make_availability(backend_available or _default_backend_available),
        probe=make_probe(
            trusted or accessibility_trusted, post_events or macos.post_event_preflight
        ),
        request_access=make_request_access(
            prompt or accessibility_prompt,
            request_post_events or macos.post_event_request,
            open_settings or _open_accessibility_settings,
        ),
    )


CAPABILITY = build_capability()
