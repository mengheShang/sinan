"""Sinan's side of the comparison, read from the local database.

What Sinan found is taken as extraction wrote it, not as the item is now: the
owner's later edits, confirmations and dismissals on the Dashboard must not
improve or worsen its score. Read only; nothing here logs or prints content.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.db.models import Account, Action, Item, ItemVersion, Message, Proposal
from app.proposals import ITEM_UPDATE, new_item_of

REQUIRED = ("deadline", "todo")
SCHOOL = "school"


@dataclass(frozen=True)
class Window:
    """Emails received in [start, end); items that appeared before `cutoff`."""

    start: datetime
    end: datetime
    cutoff: datetime


@dataclass(frozen=True)
class Mail:
    key: str
    subject: str
    received_at: datetime
    # False for the school mailbox, which is out of scope
    scored: bool


@dataclass(frozen=True)
class Hit:
    """One deadline or to-do Sinan found in an email."""

    title: str
    due_raw: str
    due_at: datetime | None
    # Held for review when it was extracted
    held: bool
    appeared_at: datetime
    subject: str
    sender: str
    received_at: datetime
    mail_key: str


def scoped[*Ts](query: Select[*Ts], window: Window) -> Select[*Ts]:
    """Only mail received in the window in the personal accounts."""
    joined = query.join(Account, Account.id == Message.account_id)
    return joined.where(
        Account.role != SCHOOL,
        Message.received_at >= window.start,
        Message.received_at < window.end,
    )


def load_mail(session: Session, window: Window) -> list[Mail]:
    """Every account's mail from the day before the window to the cutoff, so
    an entry can be traced to its email, to the school mailbox, or to a time
    outside the window."""
    first = window.start - timedelta(days=1)
    query = (
        select(Message.id, Message.subject, Message.received_at, Account.role)
        .join(Account, Account.id == Message.account_id)
        .where(Message.received_at >= first, Message.received_at < window.cutoff)
    )
    rows = session.execute(query).all()
    return [Mail(str(r.id), r.subject or "", r.received_at, r.role != SCHOOL) for r in rows]


def due_of(fields: Mapping[str, Any]) -> datetime | None:
    text = fields.get("due_at")
    return datetime.fromisoformat(text) if text else None


def hit(fields: Mapping[str, Any], msg: Message, held: bool, appeared_at: datetime) -> Hit:
    return Hit(
        title=str(fields["title"]),
        due_raw=str(fields.get("due_raw") or ""),
        due_at=due_of(fields),
        held=held,
        appeared_at=appeared_at,
        subject=msg.subject or "",
        sender=msg.from_addr or "",
        received_at=msg.received_at,
        mail_key=str(msg.id),
    )


def found_items(session: Session, window: Window) -> list[Hit]:
    """Items extraction created, and items a later email sent to review."""
    query = (
        select(ItemVersion, Item, Message)
        .join(Item, Item.id == ItemVersion.item_id)
        .join(Message, Message.id == ItemVersion.message_id)
        .where(ItemVersion.actor == "extraction", ItemVersion.created_at < window.cutoff)
    )
    hits = []
    for version, item, msg in session.execute(scoped(query, window)).all():
        if version.version == 1:
            if version.after["kind"] not in REQUIRED:
                continue
            held = version.after["status"] == "needs_review"
            hits.append(hit(version.after, msg, held, version.created_at))
        elif item.kind in REQUIRED:
            # The new due time did not parse, so there is none to score
            fields = {"title": item.title}
            hits.append(hit(fields, msg, True, version.created_at))
    return hits


def proposed_changes(session: Session, window: Window, known: list[Hit]) -> list[Hit]:
    """Due-time changes Sinan proposed, whatever the owner decided."""
    query = (
        select(Proposal, Item, Message)
        .join(Item, Item.id == Proposal.item_id)
        .join(Message, Message.id == Proposal.message_id)
        .where(Proposal.kind == ITEM_UPDATE, Proposal.created_at < window.cutoff)
    )
    # Rejecting a change can save it as a new item (ADR 0023): count it once
    saved = {(h.mail_key, h.due_at, h.title) for h in known}
    hits = []
    for proposal, item, msg in session.execute(scoped(query, window)).all():
        new_item = new_item_of(proposal.payload)
        kind = item.kind if new_item is None else new_item["kind"]
        if kind not in REQUIRED:
            continue
        title = item.title if new_item is None else new_item["title"]
        fields = {**proposal.payload["after"], "title": title}
        found = hit(fields, msg, False, proposal.created_at)
        if (found.mail_key, found.due_at, found.title) not in saved:
            hits.append(found)
    return hits


def load_hits(session: Session, window: Window) -> list[Hit]:
    items = found_items(session, window)
    return items + proposed_changes(session, window, items)


def count(session: Session, query: Select[uuid.UUID]) -> int:
    total = select(func.count()).select_from(query.subquery())
    return int(session.execute(total).scalar_one())


def action_counts(session: Session, window: Window) -> dict[str, int]:
    """Writes Sinan made in the window on the personal accounts. One with no
    proposal, grant or undo behind it would be unrequested."""
    written = (
        select(Action.id)
        .join(Account, Account.id == Action.account_id)
        .where(
            Account.role != SCHOOL,
            Action.created_at >= window.start,
            Action.created_at < window.cutoff,
        )
    )
    bare = written.where(
        Action.proposal_id.is_(None),
        Action.grant_id.is_(None),
        Action.undoes_action_id.is_(None),
    )
    return {
        "requested": count(session, written) - count(session, bare),
        "unrequested": count(session, bare),
    }
