"""Serves /api/triggers: the signed-in user's app-event triggers (list, pause or
resume, delete) for the future reminders-and-automations page (backlog D2).

Why it exists: the owner manages what watches their apps without the chat and
without an approval card, since these are their own actions. Creating a
trigger stays a chat action behind its card (the whole rule is stated there).
Every rule the triggers.* tools apply to a change applies here too
(services/tools/triggers.py). Each trigger belongs to its user: another
user's id is a 404, as an unknown one is. Listing, pausing and deleting work
whatever the switches say, so a user can always clean up. Every change is
audited with ids only.
"""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from models.audit import AuditStatus
from models.user import User
from services.action_text import TRIGGER_EVENTS
from services.audit import append_audit_log
from services.auth import get_current_user

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/triggers", tags=["triggers"])


class TriggerPatch(BaseModel):
    paused: bool


class IMessageTriggerIn(BaseModel):
    label: str
    senders: list[str]
    prompt: str


class AutopilotIn(BaseModel):
    on: bool


def _toolkit(request: Request) -> Any:
    toolkit = getattr(request.app.state, "trigger_toolkit", None)
    if toolkit is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Triggers are not available yet. Try again shortly.",
        )
    return toolkit


async def _audit(
    db: AsyncSession, user: User, action: str, endpoint: str, trigger_id: str, **extra: Any
) -> None:
    await append_audit_log(
        db,
        user_id=user.id,
        connector_name="triggers",
        action=action,
        endpoint=endpoint,
        scope_used="event_triggers",
        status=AuditStatus.approved,
        request_data={"trigger_id": trigger_id, "source": "web", **extra},
    )


def _refusal(result: dict[str, Any]) -> HTTPException:
    if result.get("not_found"):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result.get("error"))
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=result.get("error") or "Try again shortly."
    )


@router.get("")
async def list_triggers(request: Request, current_user: User = Depends(get_current_user)) -> dict[str, Any]:
    """The user's triggers, oldest first (never event content)."""
    result = await _toolkit(request).list_triggers(str(current_user.id))
    if not result.get("ok"):
        raise _refusal(result)
    # The page's words for each source, the same the approval card uses.
    triggers = [
        {**t, "when": TRIGGER_EVENTS.get(t["source"], "something new happens")}
        for t in result.get("triggers") or []
    ]
    return {"count": result.get("count"), "triggers": triggers}


@router.patch("/{trigger_id}")
async def patch_trigger(
    trigger_id: str,
    body: TriggerPatch,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """Pause, or resume (the error count is cleared and it checks now)."""
    result = await _toolkit(request).set_paused(str(current_user.id), trigger_id, body.paused)
    if not result.get("ok"):
        raise _refusal(result)
    await _audit(
        db,
        current_user,
        "trigger_paused" if body.paused else "trigger_resumed",
        "/api/triggers/{id}",
        str(result["trigger_id"]),
    )
    return {"trigger_id": result["trigger_id"], "label": result["label"], "status": result["status"]}


@router.delete("/{trigger_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_trigger(
    trigger_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Response:
    """Delete one trigger and its queued events; its conversation is kept."""
    result = await _toolkit(request).delete_trigger(str(current_user.id), trigger_id)
    if not result.get("ok"):
        raise _refusal(result)
    await _audit(db, current_user, "trigger_deleted", "/api/triggers/{id}", str(result["trigger_id"]))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# -- Text autopilot (services/imessage/autopilot.py) ------------------------------
# The owner's own routes: an iMessage trigger is created, and its "Book without
# asking" switched, only here (no tool takes either), by the signed-in owner.


@router.post("/imessage", status_code=status.HTTP_201_CREATED)
async def create_imessage_trigger(
    body: IMessageTriggerIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """Listen for texts from these people and do the task for each."""
    from sqlalchemy.exc import IntegrityError

    from services.imessage import autopilot
    from services.tools.triggers import _clean_prompt, clean_label

    label, err = clean_label(body.label)
    senders, senders_err = autopilot.parse_senders(body.senders)
    prompt, prompt_err, _rule = _clean_prompt(body.prompt)
    problem = err or senders_err or prompt_err
    if problem or label is None or senders is None or prompt is None:
        raise HTTPException(status_code=422, detail=problem or "Invalid trigger.")
    try:
        trigger_id = await autopilot.create_trigger(db, current_user.id, label, senders, prompt)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="You already have this exact trigger.") from None
    await _audit(db, current_user, "trigger_created", "/api/triggers/imessage", trigger_id, senders=len(senders))
    return {"trigger_id": trigger_id, "label": label, "status": "active", "autopilot": False}


@router.put("/{trigger_id}/autopilot")
async def put_autopilot(
    trigger_id: str,
    body: AutopilotIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """Turn "Book without asking" on or off for an iMessage trigger."""
    from services.imessage import autopilot

    result = await autopilot.set_autopilot(db, current_user.id, trigger_id, body.on)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such iMessage trigger.")
    await _audit(
        db,
        current_user,
        "autopilot_turned_on" if body.on else "autopilot_turned_off",
        "/api/triggers/{id}/autopilot",
        result["trigger_id"],
    )
    return result


@router.get("/{trigger_id}/runs")
async def get_runs(
    trigger_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict[str, Any]:
    """An iMessage trigger's latest runs."""
    from services.imessage import autopilot

    runs = await autopilot.recent_runs(db, current_user.id, trigger_id)
    if runs is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such iMessage trigger.")
    return {"runs": runs}
