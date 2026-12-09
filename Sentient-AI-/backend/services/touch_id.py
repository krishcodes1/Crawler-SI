"""Asks macOS to check the fingerprint of whoever is at this Mac.

Why it exists: api/routes/auth.py signs the owner in with Touch ID. Passkeys (WebAuthn) would
be the usual way, but the desktop app's window is a WKWebView, which refuses them for
localhost. The backend runs on the same Mac, so it asks macOS directly. Only a yes or no ever
comes back; the fingerprint stays in the Secure Enclave.

Off macOS (Docker, Windows, Linux) ``available()`` is False and ``confirm()`` never succeeds.
"""

from __future__ import annotations

import asyncio
import sys
from functools import lru_cache
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# LAPolicyDeviceOwnerAuthenticationWithBiometrics: a finger only. The other policy also takes
# the Mac's password, which is something that can be typed by software.
_BIOMETRICS_ONLY = 1
PROMPT_TIMEOUT_SECONDS = 45.0  # the app's window gives up on a silent request after 60

# One prompt at a time, so nothing can stack them up until one gets approved by reflex.
_prompt = asyncio.Lock()


class PromptBusy(Exception):
    """A Touch ID prompt is already on screen."""


@lru_cache(maxsize=1)
def _context_class() -> Any | None:
    if sys.platform != "darwin":
        return None
    try:
        import objc

        found: dict[str, Any] = {}
        objc.loadBundle(
            "LocalAuthentication",
            found,
            bundle_path="/System/Library/Frameworks/LocalAuthentication.framework",
        )
        # Without this, pyobjc can't turn a Python function into the (BOOL, NSError) reply block.
        objc.registerMetaDataForSelector(
            b"LAContext",
            b"evaluatePolicy:localizedReason:reply:",
            {
                "arguments": {
                    4: {
                        "callable": {
                            "retval": {"type": b"v"},
                            "arguments": {
                                0: {"type": b"^v"},
                                1: {"type": b"Z"},
                                2: {"type": b"@"},
                            },
                        }
                    }
                }
            },
        )
        return found["LAContext"]
    except Exception as exc:
        logger.warning("touch_id_unavailable", error=str(exc))
        return None


def available() -> bool:
    """Can a finger be checked right now? False with no sensor, no enrolled finger, the lid
    closed, or after too many wrong fingers."""
    context_class = _context_class()
    if context_class is None:
        return False
    return bool(context_class.alloc().init().canEvaluatePolicy_error_(_BIOMETRICS_ONLY, None))


async def confirm(reason: str) -> bool:
    """Show the Touch ID prompt ("... is trying to <reason>") and wait for the answer.

    False when it is cancelled, refused, unavailable or left unanswered.
    """
    if _prompt.locked():
        raise PromptBusy
    async with _prompt:
        context_class = _context_class()
        if context_class is None:
            return False
        loop = asyncio.get_running_loop()
        answer: asyncio.Future[bool] = loop.create_future()

        def settle(ok: bool) -> None:
            if not answer.done():
                answer.set_result(ok)

        def reply(ok: bool, _error: Any) -> None:  # called on one of macOS's own threads
            loop.call_soon_threadsafe(settle, bool(ok))

        context = context_class.alloc().init()
        context.setLocalizedFallbackTitle_("")  # no "Enter Password" button
        context.evaluatePolicy_localizedReason_reply_(_BIOMETRICS_ONLY, reason, reply)
        try:
            return await asyncio.wait_for(answer, PROMPT_TIMEOUT_SECONDS)
        except TimeoutError:
            return False
        finally:
            context.invalidate()  # takes an unanswered prompt off the screen
