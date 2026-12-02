"""Calendar routes: the Sinan calendar ID, and Add to calendar (Issue #104).

All sit behind the login like every other route. Adding only stores an
approved proposal; the Executor rechecks it and writes the event, and only
to the account's configured Sinan calendar (ADR 0021, decisions 3 and 7).
"""

import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.actions.calendar import CalendarError, Template, Templates, add, preview
from app.config import Settings, get_settings
from app.db.models import Account
from apps.api.clock import ClockDep
from apps.api.oauth import SessionDep

router = APIRouter()

SettingsDep = Annotated[Settings, Depends(get_settings)]
TemplateName = Literal["exam", "deadline"]
CALENDAR_ID = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$")

REFUSED = {
    "unknown_item": (status.HTTP_404_NOT_FOUND, "Unknown item"),
    "notice": (status.HTTP_409_CONFLICT, "A notice cannot be added to the calendar"),
    "not_open": (status.HTTP_409_CONFLICT, "Only an open item can be added; confirm it first"),
    "no_due": (status.HTTP_409_CONFLICT, "The item has no due time; add one first"),
    "no_calendar": (
        status.HTTP_409_CONFLICT,
        "Connect a calendar and enter the Sinan calendar ID on the Accounts page first",
    ),
    "several_calendars": (
        status.HTTP_409_CONFLICT,
        "More than one account has a Sinan calendar ID; keep it on one",
    ),
    "too_many_reminders": (422, "At most 5 reminders"),
    "bad_reminder": (422, "A reminder is between 0 minutes and 4 weeks before"),
    "changed": (
        status.HTTP_409_CONFLICT,
        "The item changed since the dialog opened; open it again",
    ),
    "already_added": (status.HTTP_409_CONFLICT, "The item is already in the calendar"),
    "unsettled": (
        status.HTTP_409_CONFLICT,
        "Sinan may have added this already. Check Google Calendar, then answer on the "
        "Activity list before adding it again",
    ),
}


def minutes_list(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(",") if part.strip())


def templates_of(settings: Settings) -> Templates:
    return Templates(
        exam=Template(
            settings.sinan_calendar_exam_minutes,
            minutes_list(settings.sinan_calendar_exam_reminders),
        ),
        deadline=Template(
            settings.sinan_calendar_deadline_minutes,
            minutes_list(settings.sinan_calendar_deadline_reminders),
        ),
    )


def refused(exc: CalendarError) -> HTTPException:
    code, detail = REFUSED.get(exc.code, (422, exc.code))
    return HTTPException(code, detail)


class CalendarIdIn(BaseModel):
    # Empty or null clears it
    calendar_id: str | None = Field(default=None, max_length=254)


@router.post("/accounts/{account_id}/calendar-id")
def set_calendar_id(
    account_id: uuid.UUID, body: CalendarIdIn, session: SessionDep
) -> dict[str, str | None]:
    """The Sinan calendar this account's calendar token may write to."""
    account = session.get(Account, account_id)
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown account")
    value = (body.calendar_id or "").strip() or None
    if value is not None and not CALENDAR_ID.match(value):
        raise HTTPException(422, "A calendar ID looks like ...@group.calendar.google.com")
    account.calendar_id = value
    session.commit()
    return {"calendar_id": value}


class PreviewOut(BaseModel):
    template: TemplateName
    summary: str
    description: str
    start: datetime
    end: datetime
    # Minutes before the start, largest first
    reminders: list[int]
    # Sent back when confirming, so exactly this is written
    payload_hash: str


@router.get("/items/{item_id}/calendar")
def calendar_preview(
    item_id: uuid.UUID,
    session: SessionDep,
    settings: SettingsDep,
    template: TemplateName | None = None,
    reminders: Annotated[list[int] | None, Query()] = None,
) -> PreviewOut:
    """What Add to calendar would write. Reads only."""
    try:
        found = preview(
            session, item_id, templates_of(settings), settings.zone(), template, reminders
        )
    except CalendarError as exc:
        raise refused(exc) from exc
    fields = found.payload["target"]["fields"]
    return PreviewOut(
        template=found.template,  # type: ignore[arg-type]
        summary=fields["summary"],
        description=fields["description"],
        start=fields["start"]["dateTime"],
        end=fields["end"]["dateTime"],
        reminders=found.reminders,
        payload_hash=found.payload_hash,
    )


class AddIn(BaseModel):
    template: TemplateName
    reminders: list[int] = Field(max_length=5)
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/items/{item_id}/calendar", status_code=status.HTTP_201_CREATED)
def calendar_add(
    item_id: uuid.UUID, body: AddIn, session: SessionDep, settings: SettingsDep, clock: ClockDep
) -> dict[str, str]:
    """The owner confirmed the dialog: store the approved calendar_create."""
    try:
        proposal = add(
            session,
            item_id,
            body.payload_hash,
            templates_of(settings),
            settings.zone(),
            clock(),
            body.template,
            body.reminders,
        )
    except CalendarError as exc:
        session.rollback()
        raise refused(exc) from exc
    session.commit()
    return {"proposal_id": str(proposal.id)}
