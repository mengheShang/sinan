"""The home page's "Sinan did this" list, and the owner's Undo (Issue #103).

All sit behind the login like every other route. Undo only asks for an
undo action; the Executor rechecks and runs it (ADR 0021, decision 9).
Settle records the owner's answer for a calendar add Sinan could not
confirm (Issue #140).
"""

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from app.actions.calendar import NotSettleable, settle
from app.actions.executor import NotUndoable, request_undo
from app.db.activity import ActivityView, PausedGrant, paused_grants, recent_actions
from apps.api.clock import ClockDep
from apps.api.oauth import SessionDep

router = APIRouter()


class ActionOut(BaseModel):
    id: uuid.UUID
    kind: str
    status: str
    error: str | None
    source: Literal["grant", "notice", "proposal"]
    grant_id: uuid.UUID | None
    grant_senders: list[str]
    grant_label: str | None
    subject: str | None
    sender: str | None
    at: datetime
    undo_status: str | None
    can_undo: bool
    can_settle: bool


class PausedOut(BaseModel):
    id: uuid.UUID
    senders: list[str]
    paused_at: datetime
    reason: str


class ActivityOut(BaseModel):
    actions: list[ActionOut]
    paused_grants: list[PausedOut]


def action_out(view: ActivityView) -> ActionOut:
    return ActionOut(
        id=view.id,
        kind=view.kind,
        status=view.status,
        error=view.error,
        source=view.source,  # type: ignore[arg-type]
        grant_id=view.grant_id,
        grant_senders=view.grant_senders,
        grant_label=view.grant_label,
        subject=view.subject,
        sender=view.sender,
        at=view.at,
        undo_status=view.undo_status,
        can_undo=view.can_undo,
        can_settle=view.can_settle,
    )


def paused_out(grant: PausedGrant) -> PausedOut:
    return PausedOut(
        id=grant.id, senders=grant.senders, paused_at=grant.paused_at, reason=grant.reason
    )


@router.get("/activity")
def activity(session: SessionDep, clock: ClockDep) -> ActivityOut:
    """Automatic actions of the last 7 days, and paused grants. Reads only."""
    now = clock()
    return ActivityOut(
        actions=[action_out(v) for v in recent_actions(session, now)],
        paused_grants=[paused_out(g) for g in paused_grants(session, now)],
    )


class UndoOut(BaseModel):
    undo_id: uuid.UUID
    status: str


@router.post("/actions/{action_id}/undo")
def undo(action_id: uuid.UUID, session: SessionDep) -> UndoOut:
    """Ask the Executor to undo a succeeded action. Asking again returns the
    same undo. 409 when the action cannot be undone."""
    try:
        made = request_undo(session, action_id)
    except NotUndoable as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "This action cannot be undone") from exc
    return UndoOut(undo_id=made.id, status=made.status)


class SettleIn(BaseModel):
    # Whether the owner found the event in Google Calendar
    present: bool


class SettleOut(BaseModel):
    status: str


@router.post("/actions/{action_id}/settle")
def settle_add(action_id: uuid.UUID, body: SettleIn, session: SessionDep) -> SettleOut:
    """The owner's answer for a calendar add Sinan could not confirm
    (Issue #140). 409 when the action is not one waiting for it."""
    try:
        action = settle(session, action_id, body.present)
    except NotSettleable as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Nothing to confirm here") from exc
    session.commit()
    return SettleOut(status=action.status)
