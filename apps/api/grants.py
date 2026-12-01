"""Standing grants, set by the signed-in owner (ADR 0021, decision 5; Issue #102).

These are the only routes that create, pause, resume or revoke a grant, and
all sit behind the login like every other route. They call app/actions/grants.py;
no model output and no Worker path reaches them.
"""

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.actions.grants import GrantError, GrantRequest, create, pause, resume, revoke
from app.db.models import MAX_CYCLE_CAP, Account, Action, AuditEvent, Grant
from apps.api.clock import ClockDep
from apps.api.oauth import SessionDep

router = APIRouter()

Kind = Literal["mark_read", "label", "archive"]
State = Literal["active", "paused", "expired", "revoked"]

# Why a request was refused, as the API reports it
REFUSED = {
    "unknown_account": "Unknown account",
    "bad_sender": "Each sender must be one exact address, like news@lists.example.org",
    "bad_senders": "Give between 1 and 50 sender addresses",
    "bad_kinds": "Choose at least one of mark read, label and archive",
    "bad_label": "A label grant needs a label that starts with Sinan/",
    "label_without_kind": "A label is only for a grant that labels",
    "bad_days": "A grant lasts between 1 and 90 days",
    "bad_cap": f"The cap is between 1 and {MAX_CYCLE_CAP} actions per cycle",
    "unknown_grant": "Unknown grant",
    "revoked": "The grant is revoked",
}


class GrantIn(BaseModel):
    account_id: uuid.UUID
    senders: list[str] = Field(min_length=1, max_length=50)
    kinds: list[Kind] = Field(min_length=1, max_length=3)
    days: int = Field(ge=1, le=90)
    label: str | None = None
    cycle_cap: int = Field(default=MAX_CYCLE_CAP, ge=1, le=MAX_CYCLE_CAP)


class GrantOut(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    account_email: str
    senders: list[str]
    kinds: list[str]
    label: str | None
    cycle_cap: int
    created_at: datetime
    expires_at: datetime
    paused_at: datetime | None
    revoked_at: datetime | None
    state: State
    # Why it was paused, when the Worker paused it over its cap
    paused_reason: str | None
    # Actions it has run, and the ones still waiting
    succeeded: int
    pending: int


def state_of(grant: Grant, now: datetime) -> State:
    if grant.revoked_at is not None:
        return "revoked"
    if now >= grant.expires_at:
        return "expired"
    if grant.paused_at is not None:
        return "paused"
    return "active"


def paused_reason(session: SessionDep, grant: Grant) -> str | None:
    if grant.paused_at is None:
        return None
    query = (
        select(AuditEvent.data)
        .where(AuditEvent.event_type == "grant.paused", AuditEvent.subject_id == grant.id)
        .order_by(AuditEvent.occurred_at.desc())
        .limit(1)
    )
    data = session.execute(query).scalar_one_or_none() or {}
    reason = data.get("reason")
    return reason if isinstance(reason, str) else "owner"


def count(session: SessionDep, grant_id: uuid.UUID, statuses: tuple[str, ...]) -> int:
    query = select(func.count()).where(Action.grant_id == grant_id, Action.status.in_(statuses))
    return int(session.execute(query).scalar_one())


def grant_out(session: SessionDep, grant: Grant, email: str, now: datetime) -> GrantOut:
    return GrantOut(
        id=grant.id,
        account_id=grant.account_id,
        account_email=email,
        senders=list(grant.senders),
        kinds=list(grant.kinds),
        label=grant.label,
        cycle_cap=grant.cycle_cap,
        created_at=grant.created_at,
        expires_at=grant.expires_at,
        paused_at=grant.paused_at,
        revoked_at=grant.revoked_at,
        state=state_of(grant, now),
        paused_reason=paused_reason(session, grant),
        succeeded=count(session, grant.id, ("succeeded",)),
        pending=count(session, grant.id, ("pending", "running")),
    )


def refused(exc: GrantError) -> HTTPException:
    code = status.HTTP_404_NOT_FOUND if exc.code.startswith("unknown") else 422
    if exc.code == "revoked":
        code = status.HTTP_409_CONFLICT
    return HTTPException(code, REFUSED.get(exc.code, exc.code))


@router.get("/grants")
def list_grants(session: SessionDep, clock: ClockDep) -> list[GrantOut]:
    """Every grant, newest first, revoked ones included."""
    query = (
        select(Grant, Account.email)
        .join(Account, Account.id == Grant.account_id)
        .order_by(Grant.created_at.desc(), Grant.id)
    )
    now = clock()
    return [grant_out(session, g, email, now) for g, email in session.execute(query).all()]


def one(session: SessionDep, grant: Grant, now: datetime) -> GrantOut:
    email = session.execute(select(Account.email).where(Account.id == grant.account_id))
    return grant_out(session, grant, email.scalar_one(), now)


@router.post("/grants", status_code=status.HTTP_201_CREATED)
def create_grant(body: GrantIn, session: SessionDep, clock: ClockDep) -> GrantOut:
    """Create a grant. Only the signed-in owner reaches this route."""
    now = clock()
    request = GrantRequest(
        account_id=body.account_id,
        senders=body.senders,
        kinds=list(body.kinds),
        days=body.days,
        label=body.label,
        cycle_cap=body.cycle_cap,
    )
    try:
        grant = create(session, request, now)
    except GrantError as exc:
        session.rollback()
        raise refused(exc) from exc
    session.commit()
    return one(session, grant, now)


Move = Literal["pause", "resume", "revoke"]


@router.post("/grants/{grant_id}/{move}")
def change_grant(grant_id: uuid.UUID, move: Move, session: SessionDep, clock: ClockDep) -> GrantOut:
    """Pause, resume or revoke a grant. A revoke is final."""
    now = clock()
    try:
        if move == "pause":
            grant = pause(session, grant_id, now)
        elif move == "resume":
            grant = resume(session, grant_id)
        else:
            grant = revoke(session, grant_id, now)
    except GrantError as exc:
        session.rollback()
        raise refused(exc) from exc
    session.commit()
    return one(session, grant, now)
