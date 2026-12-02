"""Unsubscribe from a notice's sender: the dialog, the one-click proposal, the
Executor's recheck, and what the home page shows (ADR 0021, decisions 8 and
9; Issue #106).

Owner decisions of 2026-12-01:

- It starts from a button on a notice whose email passes the one-click
  check (app.extraction.unsubscribe). The dialog shows the sender, the
  signing domain and the URL; confirming is the one-time approval.
- An approved unsubscribe proposal expires after SINAN_UNSUBSCRIBE_DAYS
  (3 by default) if the Executor has not run it.
- It needs no Google token, so the account need not have enabled actions.
- Mail from the same sender received after a successful unsubscribe is
  marked on the home page at once.

There is no undo. One sender is unsubscribed at most once at a time: a
second request for a sender with one in progress or done is refused here,
and again by the Executor's recheck.

The proposal holds the account, the sender address, the domain and the URL,
never other email content. The model plays no part. Local database writes
only; the caller commits.
Needs the owner's line-by-line review (CLAUDE.md: app/actions/).
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.actions.policy import sender_address
from app.db.models import Action, AuditEvent, Item, ItemVersion, Message, Proposal
from app.extraction.unsubscribe import check
from app.proposals import payload_hash

KIND = "unsubscribe"
NOTICE = "notice"
ACTIVE = ("open", "needs_review")
# Action statuses that mean the sender is being or has been unsubscribed
BUSY = ("pending", "running", "succeeded", "needs_confirmation")
# The same, once the Executor has started on it
STARTED = ("running", "succeeded", "needs_confirmation")


class UnsubscribeError(ValueError):
    """The notice cannot be unsubscribed from, or the request does not match;
    `code` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def source_message(session: Session, item_id: uuid.UUID) -> Message | None:
    """The email an item was first found in."""
    query = (
        select(Message)
        .join(ItemVersion, ItemVersion.message_id == Message.id)
        .where(ItemVersion.item_id == item_id, ItemVersion.version == 1)
    )
    return session.execute(query).scalar_one_or_none()


# ---- Who has been unsubscribed ----


def sender_of(target: dict[str, Any]) -> str:
    return str(target.get("sender") or "")


def busy_senders(session: Session) -> set[str]:
    """Senders with an unsubscribe waiting, running, done or to confirm.

    An approved proposal the Executor has not picked up yet counts too. A
    failed or refused one does not, so the owner may try again.
    """
    actions = select(Action.target).where(Action.kind == KIND, Action.status.in_(BUSY))
    found = {sender_of(t) for t in session.execute(actions).scalars()}
    waiting = select(Proposal.payload).where(
        Proposal.kind == KIND,
        Proposal.status == "approved",
        ~select(Action.id).where(Action.proposal_id == Proposal.id).exists(),
    )
    for payload in session.execute(waiting).scalars():
        found.add(sender_of(payload.get("target") or {}))
    return found


def unsubscribed_at(session: Session) -> dict[str, datetime]:
    """When each sender was first unsubscribed successfully."""
    query = select(Action.target, Action.finished_at).where(
        Action.kind == KIND, Action.status == "succeeded"
    )
    found: dict[str, datetime] = {}
    for target, finished in session.execute(query).all():
        sender = sender_of(target)
        if finished is None:
            continue
        if sender not in found or finished < found[sender]:
            found[sender] = finished
    return found


# ---- The dialog and the proposal ----


@dataclass(frozen=True)
class Offer:
    sender: str
    domain: str
    url: str
    message_id: uuid.UUID
    payload: dict[str, Any]
    payload_hash: str


def eligible(session: Session, item_id: uuid.UUID) -> tuple[Item, Message]:
    item = session.get(Item, item_id)
    if item is None:
        raise UnsubscribeError("unknown_item")
    if item.kind != NOTICE:
        raise UnsubscribeError("not_a_notice")
    if item.status not in ACTIVE:
        raise UnsubscribeError("not_open")
    msg = source_message(session, item_id)
    if msg is None:
        raise UnsubscribeError("no_email")
    return item, msg


def offer(session: Session, item_id: uuid.UUID) -> Offer:
    """Exactly what Unsubscribe would do for this notice, and its hash."""
    _item, msg = eligible(session, item_id)
    found = check(msg.headers or {}, msg.from_addr)
    sender = sender_address(msg.from_addr)
    if found.url is None or found.domain is None or sender is None:
        raise UnsubscribeError("not_offered")
    target = {"sender": sender, "domain": found.domain, "url": found.url}
    payload = {"account_id": str(msg.account_id), "target": target}
    return Offer(sender, found.domain, found.url, msg.id, payload, payload_hash(payload))


def request(
    session: Session, item_id: uuid.UUID, shown_hash: str, now: datetime, days: int
) -> Proposal:
    """The owner confirmed the dialog: store the approved unsubscribe.

    The payload is built again and must hash to what the dialog showed. The
    proposal names the email, not the notice, so dismissing the notice
    afterwards does not cancel it.
    """
    found = offer(session, item_id)
    if found.payload_hash != shown_hash:
        raise UnsubscribeError("changed")
    if found.sender in busy_senders(session):
        raise UnsubscribeError("already_asked")
    proposal = Proposal(
        kind=KIND,
        message_id=found.message_id,
        payload=found.payload,
        payload_hash=found.payload_hash,
        status="approved",
        decided_at=now,
        expires_at=now + timedelta(days=days),
    )
    session.add(proposal)
    session.flush()
    session.add(
        AuditEvent(
            event_type="proposal.created",
            actor="user",
            account_id=uuid.UUID(found.payload["account_id"]),
            subject_type="proposal",
            subject_id=proposal.id,
            data={"kind": KIND, "item_id": str(item_id), "reason": "unsubscribe"},
        )
    )
    return proposal


# ---- The Executor's recheck ----


def recheck(session: Session, action: Action) -> str | None:
    """Why this unsubscribe may not be sent now, or None. Reads the email
    again and runs the whole one-click check on it; the URL, the domain and
    the sender must be exactly what the owner confirmed."""
    msg = session.get(Message, action.message_id) if action.message_id else None
    if msg is None:
        return "email_missing"
    found = check(msg.headers or {}, msg.from_addr)
    if found.url is None:
        return f"invalid_{found.reason}"
    target = action.target
    same = (
        found.url == target.get("url")
        and found.domain == target.get("domain")
        and sender_address(msg.from_addr) == target.get("sender")
    )
    if not same:
        return "payload_mismatch"
    others = select(Action.target).where(
        Action.kind == KIND, Action.status.in_(STARTED), Action.id != action.id
    )
    senders = {sender_of(t) for t in session.execute(others).scalars()}
    if sender_of(target) in senders:
        return "already_unsubscribed"
    return None


# ---- The home page ----


@dataclass(frozen=True)
class NoticeState:
    # "offer" (the button), "requested" (in progress or to confirm),
    # "unsubscribed", or None when the email offers no valid one-click
    unsubscribe: str | None
    # Received after the sender was unsubscribed successfully
    still_mailing: bool


def notice_states(session: Session, item_ids: list[uuid.UUID]) -> dict[uuid.UUID, NoticeState]:
    """What each notice shows about unsubscribing. Reads only."""
    busy = busy_senders(session)
    done = unsubscribed_at(session)
    states: dict[uuid.UUID, NoticeState] = {}
    for item_id in item_ids:
        msg = source_message(session, item_id)
        if msg is None:
            continue
        sender = sender_address(msg.from_addr)
        if sender is None:
            continue
        since = done.get(sender)
        after = since is not None and msg.received_at is not None and msg.received_at > since
        states[item_id] = NoticeState(state_of(msg, sender, busy, done), after)
    return states


def state_of(msg: Message, sender: str, busy: set[str], done: dict[str, datetime]) -> str | None:
    if sender in done:
        return "unsubscribed"
    if sender in busy:
        return "requested"
    found = check(msg.headers or {}, msg.from_addr)
    return "offer" if found.url is not None else None
