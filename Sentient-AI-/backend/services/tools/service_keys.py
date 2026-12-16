"""Implements service_keys.save_from_clipboard: saves the API key the owner just
copied (on the provider's page, in their own Chrome, through desktop control) as
one of Crawler's service keys, without the key ever passing through the model.

Why it exists: Security -> Service keys asks the owner to fetch each key by hand.
With this tool Crawler does it: desktop.act clicks the page's copy button, and
this tool reads the clipboard here, locally, with macOS's ``/usr/bin/pbpaste``
(``create_subprocess_exec``, never a shell), checks the key's shape for that
service, and stores it through the Settings Save path
(api/routes/security_keys.store_tested_key: .env and unreadable-blob refusals,
the rate limit, the service's own test, the encrypted store and the
service_key_updated audit row). It then empties the clipboard with
``/usr/bin/pbcopy``. The result names only the key's last four characters; the
key is never in a result, a log line, an error or the audit details.

Owner only (checked here against the users table, whatever offered the tool),
WRITE with an approval card, gated on "Control this computer", and never offered
to an unattended run (services/automation/fence.py). Every failure is
``{"ok": False, "error": ...}``: no exception escapes ``execute()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import uuid
from typing import Any, Awaitable, Callable, Optional

import structlog
from sqlalchemy import select

from models.user import User
from services.reputation.keys import service_key_specs

logger = structlog.get_logger(__name__)

# Absolute, so a PATH entry ahead of /usr/bin can never stand in for them.
PBPASTE = "/usr/bin/pbpaste"
PBCOPY = "/usr/bin/pbcopy"
CLIPBOARD_TIMEOUT_S = 5.0
# A key is at most a few dozen characters; a clipboard this large is never one.
MAX_CLIPBOARD_BYTES = 4096

SERVICE_NAMES: tuple[str, ...] = tuple(spec.name for spec in service_key_specs())

Spawn = Callable[..., Awaitable[Any]]


class ServiceKeysError(Exception):
    """A refusal whose message is safe to show the model (never the key)."""


def _error(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


class ServiceKeysToolkit:
    """*installation* is the app's InstallationService (main.py); unwired,
    every call is refused. *spawn* stands in for
    ``asyncio.create_subprocess_exec`` in tests, *platform* for sys.platform."""

    def __init__(
        self,
        installation: Any = None,
        session_factory: Optional[Callable[[], Any]] = None,
        *,
        spawn: Optional[Spawn] = None,
        platform: str = sys.platform,
    ) -> None:
        self._installation = installation
        self._session_factory = session_factory
        self._spawn = spawn
        self._platform = platform

    async def execute(self, action: str, params: dict[str, Any], user_id: str) -> dict[str, Any]:
        if action != "save_from_clipboard":
            return _error(f"Unknown service_keys action '{action}'.")
        params = params or {}
        if set(params) - {"service"}:
            return _error("service_keys.save_from_clipboard takes only 'service'.")
        try:
            return await self.save_from_clipboard(params.get("service"), user_id)
        except ServiceKeysError as exc:
            return _error(str(exc))
        except Exception as exc:  # last resort: never raise into the agent loop
            logger.warning("service_key_from_clipboard_failed", error_type=type(exc).__name__)
            return _error("service_keys.save_from_clipboard failed.")

    async def save_from_clipboard(self, service: Any, user_id: str) -> dict[str, Any]:
        # Imported here: the route module pulls in FastAPI's request stack.
        from fastapi import HTTPException

        from api.routes import security_keys as key_routes

        spec = key_routes.spec_for(service) if isinstance(service, str) else None
        if spec is None:
            raise ServiceKeysError(f"'service' must be one of: {', '.join(SERVICE_NAMES)}.")
        if self._installation is None or self._session_factory is None:
            raise ServiceKeysError("Saving service keys is not set up in this process.")
        owner = await self._owner_id(user_id)
        if owner is None:
            raise ServiceKeysError("Only the owner of this install can save service keys.")
        if self._platform != "darwin":
            raise ServiceKeysError("Reading the clipboard works on macOS only.")
        raw = await self._run(PBPASTE)
        text = raw.decode("utf-8", errors="replace").strip() if len(raw) <= MAX_CLIPBOARD_BYTES else ""
        if not spec.key_pattern.fullmatch(text):
            raise ServiceKeysError(
                f"The clipboard doesn't hold a {spec.label} key. Copy the key first."
            )
        try:
            result = await key_routes.store_tested_key(
                self._installation, spec, text, actor_id=owner
            )
        except HTTPException as exc:
            # A fixed sentence or the tester's, scrubbed (never the key).
            logger.info("service_key_from_clipboard", service=spec.name, ok=False)
            raise ServiceKeysError(f"{spec.label} key not saved: {exc.detail}") from None
        finally:
            # A copied key never lingers on the clipboard, saved or not.
            try:
                await self._run(PBCOPY, stdin=b"")
            except ServiceKeysError:
                logger.warning("service_key_clipboard_not_cleared", service=spec.name)
        logger.info("service_key_from_clipboard", service=spec.name, ok=True)
        return {
            "ok": True,
            "saved": True,
            "service": spec.name,
            "ends_with": text[-4:],
            "test": result.detail,
        }

    async def _owner_id(self, user_id: str) -> Optional[uuid.UUID]:
        try:
            uid = uuid.UUID(str(user_id))
        except ValueError:
            return None
        assert self._session_factory is not None
        async with self._session_factory() as session:
            is_admin = await session.scalar(select(User.is_admin).where(User.id == uid))
        return uid if is_admin else None

    async def _run(self, binary: str, stdin: Optional[bytes] = None) -> bytes:
        spawn = self._spawn or asyncio.create_subprocess_exec
        try:
            proc = await spawn(
                binary,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ServiceKeysError("The clipboard could not be read on this computer.") from exc
        try:
            out, _ = await asyncio.wait_for(proc.communicate(stdin), CLIPBOARD_TIMEOUT_S)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise ServiceKeysError("The clipboard did not answer in time.")
        if proc.returncode:
            raise ServiceKeysError("The clipboard could not be read on this computer.")
        return out or b""
