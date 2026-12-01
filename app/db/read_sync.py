"""Keep a notice's read state in step with Gmail (ADR 0021, decision 6; Issue #101).

The Dashboard has no separate "read" state for a notice: dismissing it is
the owner saying "seen".

Dashboard to Gmail (`request_mark_read`): dismissing a notice, alone or with
Dismiss all, also asks the Executor to mark its email read. The click is the
one-time approval, so the `mark_read` proposal is stored already approved;
the Executor rechecks it and runs it. Nothing is asked when:

- the email is already read (no UNREAD in its stored labels),
- the same email still has an open deadline or to-do, so the unread mark
  keeps pointing at work,
- the email's account has not enabled actions (no write token), or
- a mark_read proposal for the email already exists: dismissing again, or
  dismissing two notices from one email, asks once.

Gmail to Dashboard (`apply_gmail_read`): when sync sees an email lose UNREAD,
its stored labels are updated and its open notices are dismissed, with actor
`system` and the reason in the version row. Deadlines and to-dos are never
changed this way. This direction needs only the read token.

Local database writes only; the caller commits. Audit events hold IDs and
statuses only.
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.db.models import AuditEvent, Credential, Item, ItemVersion, Message, Proposal
from app.proposals import payload_hash

NOTICE = "notice"
WORK = ("deadline", "todo")
ACTIVE = ("open", "needs_review")
# An approved mark_read waits this long for the Executor before it lapses
TTL = timedelta(days=7)
READ_REASON = "read_in_gmail"


def source_message(session: Session, item_id: uuid.UUID) -> Message | None:
    """The email an item was first found in."""
    query = (
        select(Message)
        .join(ItemVersion, ItemVersion.message_id == Message.id)
        .where(ItemVersion.item_id == item_id, ItemVersion.version == 1)
    )
    return session.execute(query).scalar_one_or_none()


def has_open_work(session: Session, message_id: uuid.UUID) -> bool:
    """Whether a deadline or to-do from this email is still open."""
    linked = select(ItemVersion.item_id).where(ItemVersion.message_id == message_id)
    query = select(Item.id).where(Item.id.in_(linked), Item.kind.in_(WORK), Item.status.in_(ACTIVE))
    return session.execute(query.limit(1)).first() is not None


def actions_enabled(session: Session, account_id: uuid.UUID) -> bool:
    query = select(Credential.id).where(
        Credential.account_id == account_id,
        Credential.purpose == "write",
        Credential.needs_reauth.is_(False),
    )
    return session.execute(query).first() is not None


def already_asked(session: Session, message_id: uuid.UUID) -> bool:
    query = select(exists().where(Proposal.kind == "mark_read", Proposal.message_id == message_id))
    return bool(session.execute(query).scalar())


def skip_reason(session: Session, msg: Message) -> str | None:
    if "UNREAD" not in (msg.label_ids or []):
        return "already_read"
    if has_open_work(session, msg.id):
        return "open_work"
    if not actions_enabled(session, msg.account_id):
        return "actions_off"
    if already_asked(session, msg.id):
        return "already_asked"
    return None


def mark_read_proposal(msg: Message, now: datetime) -> Proposal:
    payload = {"account_id": str(msg.account_id), "target": {"gmail_id": msg.provider_msg_id}}
    return Proposal(
        kind="mark_read",
        message_id=msg.id,
        payload=payload,
        payload_hash=payload_hash(payload),
        status="approved",
        decided_at=now,
        expires_at=now + TTL,
    )


def request_mark_read(
    session: Session, item_ids: list[uuid.UUID], now: datetime
) -> list[uuid.UUID]:
    """Ask the Executor to mark read the emails of these dismissed notices.

    Returns the IDs of the proposals made. Items that are not dismissed
    notices are ignored.
    """
    made: list[uuid.UUID] = []
    for item_id in item_ids:
        item = session.get(Item, item_id)
        if item is None or item.kind != NOTICE or item.status != "dismissed":
            continue
        msg = source_message(session, item_id)
        if msg is None or skip_reason(session, msg) is not None:
            continue
        proposal = mark_read_proposal(msg, now)
        session.add(proposal)
        session.flush()
        data = {"to": "approved", "item_id": str(item_id), "reason": "notice_dismissed"}
        session.add(
            AuditEvent(
                event_type="proposal.created",
                actor="user",
                account_id=msg.account_id,
                subject_type="proposal",
                subject_id=proposal.id,
                data=data,
            )
        )
        made.append(proposal.id)
    return made


def next_version(session: Session, item_id: uuid.UUID) -> int:
    query = select(func.max(ItemVersion.version)).where(ItemVersion.item_id == item_id)
    return int(session.execute(query).scalar_one() or 0) + 1


def dismiss_read_notice(session: Session, item: Item, msg: Message) -> None:
    number = next_version(session, item.id)
    session.add(
        ItemVersion(
            item_id=item.id,
            version=number,
            change_type="status",
            actor="system",
            before={"status": item.status},
            after={"status": "dismissed", "reason": READ_REASON},
            message_id=msg.id,
        )
    )
    data = {"from": item.status, "to": "dismissed", "version": number, "reason": READ_REASON}
    session.add(
        AuditEvent(
            event_type="item.status",
            actor="system",
            account_id=msg.account_id,
            subject_type="item",
            subject_id=item.id,
            data=data,
        )
    )
    item.status = "dismissed"


def apply_gmail_read(session: Session, account_id: uuid.UUID, gmail_ids: list[str]) -> int:
    """Emails read in Gmail: drop UNREAD from their stored labels and dismiss
    their open notices. Returns how many notices were dismissed."""
    if not gmail_ids:
        return 0
    query = select(Message).where(
        Message.account_id == account_id, Message.provider_msg_id.in_(gmail_ids)
    )
    dismissed = 0
    for msg in session.execute(query).scalars():
        msg.label_ids = [x for x in (msg.label_ids or []) if x != "UNREAD"]
        first = select(ItemVersion.item_id).where(
            ItemVersion.message_id == msg.id, ItemVersion.version == 1
        )
        notices = (
            select(Item)
            .where(Item.id.in_(first), Item.kind == NOTICE, Item.status == "open")
            .with_for_update()
        )
        for item in session.execute(notices).scalars():
            dismiss_read_notice(session, item, msg)
            dismissed += 1
    session.flush()
    return dismissed
