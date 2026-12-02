"""Calendar events for items: the dialog, the one-click proposal, and following
due-time changes (ADR 0021, decisions 3, 7 and 9; Issue #104).

Owner decisions of 2026-12-01: the Sinan calendar ID is a Dashboard setting
(`accounts.calendar_id`); a new due time, from an approved email change or
the owner's Edit due, moves the item's event automatically; a deadline event
lasts 30 minutes from the due time, an exam 2 hours.

- `preview` builds exactly what will be written: title and course, the due
  text, start, end and pop-up reminders, from a template the keyword rule
  preselects (exam, midterm, final, quiz) or the owner picks. Its hash is the
  hash of the proposal payload, so `add` can check the owner confirmed
  exactly what was shown.
- `add` stores an approved `calendar_create` proposal; the Executor runs it.
- `follow_due_change` stores an approved `calendar_update` when an item with
  a live event gets a new due time.
- An add that has not settled (approved but not run, pending, running, or
  waiting for the owner's confirmation) blocks another, so an event whose
  read-back failed is not written twice (Issue #140). `settle` records the
  owner's answer for an add in `needs_confirmation`: the event is there
  (succeeded) or it is not (failed, and the item can be added again).

The event ID comes from the item and how many times it was added before, so
the preview and the confirmed proposal agree, a retry finds the same event,
and adding again after an undo makes a fresh one. The event holds the
title, course and due text only, never evidence or other email content. The
model plays no part.

Local database writes only; the caller commits.
Needs the owner's line-by-line review (CLAUDE.md: app/actions/).
"""

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from app.db.models import Account, Action, AuditEvent, Credential, Item, Proposal
from app.items.changes import current_version
from app.proposals import payload_hash

EXAM_WORDS = re.compile(r"\b(exam|midterm|final|quiz)\b", re.IGNORECASE)
TTL = timedelta(days=7)
MAX_REMINDERS = 5
MAX_MINUTES = 40320


@dataclass(frozen=True)
class Template:
    minutes: int
    reminders: tuple[int, ...]


@dataclass(frozen=True)
class Templates:
    exam: Template
    deadline: Template

    def get(self, name: str) -> Template:
        return self.exam if name == "exam" else self.deadline


class CalendarError(ValueError):
    """The item cannot be added, or the request does not match; `code` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def template_for(title: str) -> str:
    """The keyword rule: exam words preselect the exam template."""
    return "exam" if EXAM_WORDS.search(title) else "deadline"


def check_reminders(reminders: list[int]) -> list[int]:
    if len(reminders) > MAX_REMINDERS:
        raise CalendarError("too_many_reminders")
    for minutes in reminders:
        if not 0 <= minutes <= MAX_MINUTES:
            raise CalendarError("bad_reminder")
    return sorted(set(reminders), reverse=True)


def summary_of(item: Item) -> str:
    return f"{item.course} · {item.title}" if item.course else item.title


def times(due: datetime, minutes: int, zone: ZoneInfo) -> tuple[dict[str, str], dict[str, str]]:
    start = due.astimezone(zone)
    end = start + timedelta(minutes=minutes)
    name = str(zone)
    return (
        {"dateTime": start.isoformat(), "timeZone": name},
        {"dateTime": end.isoformat(), "timeZone": name},
    )


def event_fields(item: Item, minutes: int, reminders: list[int], zone: ZoneInfo) -> dict[str, Any]:
    """What the event holds: title and course, due text, times, reminders."""
    if item.due_at is None:
        raise CalendarError("no_due")
    start, end = times(item.due_at, minutes, zone)
    overrides = [{"method": "popup", "minutes": m} for m in reminders]
    return {
        "summary": summary_of(item),
        "description": f"Due: {item.due_raw or ''}\nAdded by Sinan",
        "start": start,
        "end": end,
        "reminders": {"useDefault": False, "overrides": overrides},
    }


def calendar_account(session: Session) -> Account:
    """The one account with a usable calendar token and a Sinan calendar ID."""
    usable = select(Credential.account_id).where(
        Credential.purpose == "calendar", Credential.needs_reauth.is_(False)
    )
    query = select(Account).where(Account.id.in_(usable), Account.calendar_id.is_not(None))
    found = list(session.execute(query).scalars())
    if not found:
        raise CalendarError("no_calendar")
    if len(found) > 1:
        raise CalendarError("several_calendars")
    return found[0]


def event_id_for(session: Session, item_id: uuid.UUID) -> str:
    """Sinan's ID for this item's next event: the item and how often it was
    added before. Hex, which Google accepts as base32hex."""
    made = select(func.count()).where(
        Proposal.kind == "calendar_create", Proposal.item_id == item_id
    )
    times_added = int(session.execute(made).scalar_one())
    text = f"sinan-event:{item_id}:{times_added}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def eligible(item: Item | None) -> Item:
    if item is None:
        raise CalendarError("unknown_item")
    if item.kind == "notice":
        raise CalendarError("notice")
    if item.status != "open":
        raise CalendarError("not_open")
    if item.due_at is None:
        raise CalendarError("no_due")
    return item


UNSETTLED = ("pending", "running", "needs_confirmation")


def unsettled_add(session: Session, item_id: uuid.UUID) -> bool:
    """Whether an add of this item may still write, or may have written
    without Sinan knowing: an approved proposal with no action yet, or an
    action that has not settled."""
    acting = select(Action.id).where(
        Action.kind == "calendar_create",
        Action.item_id == item_id,
        Action.status.in_(UNSETTLED),
    )
    if session.execute(acting.limit(1)).first() is not None:
        return True
    has_action = select(Action.id).where(Action.proposal_id == Proposal.id).exists()
    waiting = select(Proposal.id).where(
        Proposal.kind == "calendar_create",
        Proposal.item_id == item_id,
        Proposal.status == "approved",
        ~has_action,
    )
    return session.execute(waiting.limit(1)).first() is not None


@dataclass(frozen=True)
class Preview:
    template: str
    reminders: list[int]
    payload: dict[str, Any]
    payload_hash: str


def preview(
    session: Session,
    item_id: uuid.UUID,
    templates: Templates,
    zone: ZoneInfo,
    template: str | None = None,
    reminders: list[int] | None = None,
) -> Preview:
    """Exactly what Add to calendar would write, and its hash."""
    item = eligible(session.get(Item, item_id))
    if unsettled_add(session, item.id):
        raise CalendarError("unsettled")
    account = calendar_account(session)
    name = template if template in ("exam", "deadline") else template_for(item.title)
    chosen = templates.get(name)
    wanted = check_reminders(list(chosen.reminders) if reminders is None else reminders)
    fields = event_fields(item, chosen.minutes, wanted, zone)
    target = {
        "calendar_id": account.calendar_id,
        "event_id": event_id_for(session, item.id),
        "fields": fields,
    }
    payload = {"account_id": str(account.id), "target": target}
    return Preview(name, wanted, payload, payload_hash(payload))


def proposal_for(
    item: Item, payload: dict[str, Any], kind: str, session: Session, now: datetime
) -> Proposal:
    return Proposal(
        kind=kind,
        item_id=item.id,
        base_version=current_version(session, item.id),
        payload=payload,
        payload_hash=payload_hash(payload),
        status="approved",
        decided_at=now,
        expires_at=now + TTL,
    )


def audit(proposal: Proposal, account_id: uuid.UUID, reason: str) -> AuditEvent:
    return AuditEvent(
        event_type="proposal.created",
        actor="user",
        account_id=account_id,
        subject_type="proposal",
        subject_id=proposal.id,
        data={"kind": proposal.kind, "item_id": str(proposal.item_id), "reason": reason},
    )


def add(
    session: Session,
    item_id: uuid.UUID,
    shown_hash: str,
    templates: Templates,
    zone: ZoneInfo,
    now: datetime,
    template: str | None = None,
    reminders: list[int] | None = None,
) -> Proposal:
    """The owner confirmed the dialog: store the approved calendar_create.

    The payload is built again and must hash to what the dialog showed.
    """
    found = preview(session, item_id, templates, zone, template, reminders)
    if found.payload_hash != shown_hash:
        raise CalendarError("changed")
    item = eligible(session.get(Item, item_id))
    if live_event(session, item.id) is not None:
        raise CalendarError("already_added")
    proposal = proposal_for(item, found.payload, "calendar_create", session, now)
    session.add(proposal)
    session.flush()
    account_id = uuid.UUID(found.payload["account_id"])
    session.add(audit(proposal, account_id, "add_to_calendar"))
    return proposal


@dataclass(frozen=True)
class LiveEvent:
    account_id: uuid.UUID
    calendar_id: str
    event_id: str
    # The fields last written to it
    fields: dict[str, Any]


def live_event(session: Session, item_id: uuid.UUID) -> LiveEvent | None:
    """The item's event Sinan created and nothing has deleted yet."""
    undo = aliased(Action)
    created = (
        select(Action)
        .outerjoin(undo, (undo.undoes_action_id == Action.id) & (undo.status == "succeeded"))
        .where(
            Action.item_id == item_id,
            Action.kind == "calendar_create",
            Action.status == "succeeded",
            undo.id.is_(None),
        )
        .order_by(Action.finished_at.desc())
        .limit(1)
    )
    action = session.execute(created).scalar_one_or_none()
    if action is None:
        return None
    event_id = str(action.target["event_id"])
    latest = (
        select(Action.target)
        .where(
            Action.kind.in_(("calendar_create", "calendar_update")),
            Action.status == "succeeded",
            Action.target["event_id"].astext == event_id,
        )
        .order_by(Action.finished_at.desc())
        .limit(1)
    )
    target = session.execute(latest).scalar_one()
    return LiveEvent(
        action.account_id, str(action.target["calendar_id"]), event_id, dict(target["fields"])
    )


def duration(fields: dict[str, Any]) -> int:
    start = datetime.fromisoformat(fields["start"]["dateTime"])
    end = datetime.fromisoformat(fields["end"]["dateTime"])
    return int((end - start).total_seconds() // 60)


def follow_due_change(
    session: Session, item_id: uuid.UUID, zone: ZoneInfo, now: datetime
) -> Proposal | None:
    """An item with a live event got a new due time: store an approved
    calendar_update that moves the event, keeping its length and reminders.
    The owner's approval of the new due time is the approval (owner,
    2026-12-01). Returns None when there is no event or no due time."""
    item = session.get(Item, item_id)
    if item is None or item.due_at is None:
        return None
    event = live_event(session, item_id)
    if event is None:
        return None
    old = event.fields
    start, end = times(item.due_at, duration(old), zone)
    fields = {
        **old,
        "summary": summary_of(item),
        "description": f"Due: {item.due_raw or ''}\nAdded by Sinan",
        "start": start,
        "end": end,
    }
    if fields == old:
        return None
    target = {"calendar_id": event.calendar_id, "event_id": event.event_id, "fields": fields}
    payload = {"account_id": str(event.account_id), "target": target}
    proposal = proposal_for(item, payload, "calendar_update", session, now)
    session.add(proposal)
    session.flush()
    session.add(audit(proposal, event.account_id, "due_changed"))
    return proposal


def in_calendar(session: Session) -> set[uuid.UUID]:
    """Items that have a live Sinan event, for the Dashboard."""
    undo = aliased(Action)
    query = (
        select(Action.item_id)
        .outerjoin(undo, (undo.undoes_action_id == Action.id) & (undo.status == "succeeded"))
        .where(
            Action.kind == "calendar_create",
            Action.status == "succeeded",
            Action.item_id.is_not(None),
            undo.id.is_(None),
        )
    )
    return {i for i in session.execute(query).scalars() if i is not None}


class NotSettleable(Exception):
    """The action is not a calendar add waiting for the owner's confirmation."""


def settled_audit(action: Action, present: bool) -> AuditEvent:
    return AuditEvent(
        event_type=f"action.{action.status}",
        actor="user",
        account_id=action.account_id,
        subject_type="action",
        subject_id=action.id,
        data={"kind": action.kind, "settled": "present" if present else "not_found"},
    )


def executed(proposal: Proposal, action: Action) -> AuditEvent:
    proposal.status = "executed"
    return AuditEvent(
        event_type="proposal.executed",
        actor="user",
        subject_type="proposal",
        subject_id=proposal.id,
        data={"from": "approved", "to": "executed", "action_id": str(action.id)},
    )


def settle(session: Session, action_id: uuid.UUID, present: bool) -> Action:
    """The owner checked Google Calendar for an add Sinan could not confirm.

    Present: the add succeeded, so the item is in the calendar, follows due
    changes and can be undone. Not there: it failed, and the item can be
    added again. Nothing is sent to Google; the owner's answer is the record.
    """
    query = select(Action).where(Action.id == action_id).with_for_update()
    action = session.execute(query).scalar_one_or_none()
    if action is None or action.kind != "calendar_create":
        raise NotSettleable(str(action_id))
    if action.status != "needs_confirmation":
        raise NotSettleable(str(action_id))
    if not present:
        action.status = "failed"
        action.error = "owner_not_found"
        session.add(settled_audit(action, present))
        return action
    # Undo deletes the event by this ID: the one Sinan wrote
    action.result = {"event_id": action.target["event_id"]}
    action.status = "succeeded"
    action.error = None
    session.add(settled_audit(action, present))
    if action.proposal_id is not None:
        proposal = session.get(Proposal, action.proposal_id, with_for_update=True)
        if proposal is not None and proposal.status == "approved":
            session.add(executed(proposal, action))
    return action
