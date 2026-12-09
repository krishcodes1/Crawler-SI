"""Serves webhooks for scheduled tasks: the owner turns a task's webhook on
(or rotates its token) and off, and anything outside Crawler that holds the
token can POST an event to it, which runs that task once with the event as
data.

Why it exists: an external service (GitHub, a form, a home-automation box)
can start one of the owner's own approved tasks without anyone prompting
Crawler. The security rules:
- the token is 256 random bits, shown to the owner once and stored only as
  its sha256; it never passes through the model or the chat;
- a wrong token and an unknown task get the same 404, compared in constant
  time, so a caller learns nothing; five wrong tokens in a row from one
  client lock it out for a minute (429 with Retry-After), before any token
  is compared;
- a token in the query string (``?token=``) is refused with 400 and never
  logged (query strings reach access logs; core/logging_config.py strips
  this path's);
- a body over 32 KB is refused; the event reaches the run only as untrusted
  seed data (the runtime's envelope and taint rules), never as the prompt;
- the run is the task's own fenced run: its listed reads, writes only as
  approval cards, the shared daily budget, at most once a minute per task
  (services/notifications/schedules.ScheduleService.fire);
- 200 means admitted, not finished: the answer carries the run's id, and
  the same ``Idempotency-Key`` for the same task within 24 hours gets that
  run back instead of a new one (or a 429).

The API listens on 127.0.0.1 only; a caller on another machine reaches it
through Tailscale or an SSH tunnel (README, "Automations").
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from models.audit import AuditStatus
from models.scheduled_task import ScheduledTask
from models.user import User
from services.audit import append_audit_log
from services.auth import AccountLockout, get_current_user

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["webhooks"])

MAX_BODY_BYTES = 32 * 1024
SEED_CHARS = 8000
_NOT_FOUND = "Not found."
# Wrong tokens per client before a one-minute lockout (the login lockout's
# counter, keyed on the client address instead of an email).
bad_token_lockout = AccountLockout(threshold=5, duration_minutes=1)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_matches(token: str, stored: Any) -> bool:
    """Constant time; a missing hash is compared against a dummy so a
    caller cannot time the difference."""
    expected = stored if isinstance(stored, str) and len(stored) == 64 else "0" * 64
    return hmac.compare_digest(token_hash(token), expected) and expected == stored


def seed_of(body: bytes, content_type: str) -> dict[str, Any]:
    """The event as the run sees it: JSON when it parses, else text, cut to
    SEED_CHARS. Headers are never kept (they can carry the sender's keys)."""
    text = body.decode("utf-8", errors="replace")
    payload: Any = text
    if text.strip():
        try:
            payload = json.loads(text)
        except ValueError:
            pass
    if len(json.dumps(payload, default=str)) > SEED_CHARS:
        payload = text[:SEED_CHARS]
        return {
            "event": "webhook",
            "content_type": content_type[:100],
            "payload": payload,
            "truncated": True,
        }
    return {"event": "webhook", "content_type": content_type[:100], "payload": payload}


async def _owned_prompt_task(db: AsyncSession, user: User, task_id: uuid.UUID) -> ScheduledTask:
    row = (
        await db.execute(
            select(ScheduledTask).where(
                ScheduledTask.id == task_id,
                ScheduledTask.user_id == user.id,
                ScheduledTask.kind == "prompt",
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="I couldn't find that scheduled task."
        )
    return row


async def _audit(db: AsyncSession, user: User, action: str, task_id: uuid.UUID) -> None:
    await append_audit_log(
        db,
        user_id=user.id,
        connector_name="schedule",
        action=action,
        endpoint="/api/schedules/{task_id}/webhook",
        scope_used="scheduled_tasks",
        status=AuditStatus.approved,
        request_data={"task_id": str(task_id), "source": "web"},
    )


@router.post("/schedules/{task_id}/webhook", status_code=status.HTTP_201_CREATED)
async def enable_webhook(
    task_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """Turn the task's webhook on, or rotate its token (the old one stops
    working). The token is in this response only."""
    row = await _owned_prompt_task(db, current_user, task_id)
    token = secrets.token_urlsafe(32)
    row.options = {**(row.options or {}), "webhook": token_hash(token)}
    await _audit(db, current_user, "webhook_on", task_id)
    await db.commit()
    return {
        "task_id": str(task_id),
        "url": f"/api/webhooks/{task_id}",
        "token": token,
        "header": "Authorization: Bearer <token>",
        "note": "Copy the token now: it is not shown again. Turning the webhook on again makes a new one.",
    }


@router.delete("/schedules/{task_id}/webhook", status_code=status.HTTP_204_NO_CONTENT)
async def disable_webhook(
    task_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Response:
    row = await _owned_prompt_task(db, current_user, task_id)
    row.options = {k: v for k, v in (row.options or {}).items() if k != "webhook"}
    await _audit(db, current_user, "webhook_off", task_id)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/webhooks/{task_id}")
async def receive_webhook(
    task_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db, scope="function")
) -> dict[str, Any]:
    """Admit one run of the task with the posted event and answer with its
    id. Token in ``Authorization: Bearer <token>`` or ``X-Crawler-Token``."""
    if "token" in request.query_params:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Send the token in the Authorization header, never in the URL.",
        )
    client = request.client.host if request.client else "unknown"
    locked_for, _ = await bad_token_lockout.begin_attempt(client)
    if locked_for:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many wrong tokens. Try again later.",
            headers={"Retry-After": str(locked_for)},
        )
    auth = request.headers.get("authorization", "")
    token = (
        auth[7:].strip()
        if auth[:7].lower() == "bearer "
        else request.headers.get("x-crawler-token", "")
    )
    row = await db.get(ScheduledTask, task_id)
    stored = (
        (row.options or {}).get("webhook")
        if row is not None and isinstance(row.options, dict)
        else None
    )
    if not token or not token_matches(token, stored):
        logger.info("webhook_refused", task_id=str(task_id))
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await bad_token_lockout.reset(client)

    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Body over 32 KB."
            )

    service = getattr(request.app.state, "schedules", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Not ready yet."
        )
    result = await service.fire(
        task_id,
        trigger="webhook",
        data=seed_of(body, request.headers.get("content-type", "")),
        idempotency_key=request.headers.get("idempotency-key", "").strip()[:255] or None,
    )
    if result.get("ok"):
        # Admitted (or the run this Idempotency-Key admitted), not finished.
        return {"ok": True, "admitted": True, "run_id": result["run_id"], "replayed": bool(result.get("replayed"))}
    if result.get("rate_limited"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="This task ran under a minute ago.",
        )
    if result.get("capability_off"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Scheduled tasks are switched off."
        )
    # Paused, stopped or no longer a prompt task: same answer as a bad token.
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
