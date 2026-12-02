"""Unsubscribe routes (ADR 0021, decision 8; Issue #106).

Behind the login like every other route. The preview reads only; confirming
stores an approved proposal, and the Executor rechecks it and sends the one
request. Nothing here makes a network call.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.actions.unsubscribe import UnsubscribeError, offer, request
from app.config import Settings, get_settings
from apps.api.clock import ClockDep
from apps.api.oauth import SessionDep

router = APIRouter()

SettingsDep = Annotated[Settings, Depends(get_settings)]

REFUSED = {
    "unknown_item": (status.HTTP_404_NOT_FOUND, "Unknown item"),
    "not_a_notice": (status.HTTP_409_CONFLICT, "Only a notice offers Unsubscribe"),
    "not_open": (status.HTTP_409_CONFLICT, "The notice is no longer open"),
    "no_email": (status.HTTP_409_CONFLICT, "The notice's email is not stored"),
    "not_offered": (
        status.HTTP_409_CONFLICT,
        "This email offers no verified one-click unsubscribe",
    ),
    "changed": (status.HTTP_409_CONFLICT, "The request changed since the dialog opened"),
    "already_asked": (
        status.HTTP_409_CONFLICT,
        "This sender is already being, or has been, unsubscribed",
    ),
}


def refused(exc: UnsubscribeError) -> HTTPException:
    code, detail = REFUSED.get(exc.code, (422, exc.code))
    return HTTPException(code, detail)


class OfferOut(BaseModel):
    sender: str
    # The domain whose DKIM signature covers the unsubscribe headers
    domain: str
    url: str
    # Days the approval waits for the Executor before it lapses
    expires_in_days: int
    # Sent back when confirming, so exactly this is sent
    payload_hash: str


@router.get("/items/{item_id}/unsubscribe")
def unsubscribe_offer(item_id: uuid.UUID, session: SessionDep, settings: SettingsDep) -> OfferOut:
    """What Unsubscribe would send for this notice. Reads only."""
    try:
        found = offer(session, item_id)
    except UnsubscribeError as exc:
        raise refused(exc) from exc
    return OfferOut(
        sender=found.sender,
        domain=found.domain,
        url=found.url,
        expires_in_days=settings.sinan_unsubscribe_days,
        payload_hash=found.payload_hash,
    )


class ConfirmIn(BaseModel):
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/items/{item_id}/unsubscribe", status_code=status.HTTP_201_CREATED)
def unsubscribe_confirm(
    item_id: uuid.UUID,
    body: ConfirmIn,
    session: SessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> dict[str, str]:
    """The owner confirmed the dialog: store the approved unsubscribe."""
    try:
        proposal = request(
            session, item_id, body.payload_hash, clock(), settings.sinan_unsubscribe_days
        )
    except UnsubscribeError as exc:
        session.rollback()
        raise refused(exc) from exc
    session.commit()
    return {"proposal_id": str(proposal.id)}
