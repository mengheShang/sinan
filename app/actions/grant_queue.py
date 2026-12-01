"""The Worker's grant step: turn new mail that a grant covers into pending
actions (ADR 0021, decision 5, amended 2026-12-01; Issue #102).

After each sync and extraction, for each grant that is active now:

1. Look at the account's emails received after the grant was created.
2. For each email and each of the grant's kinds, apply the same policy the
   Executor rechecks with (app.actions.policy.grant_refusal, through
   app.actions.executor.facts_for), and skip what already has an action
   (the deterministic grant key).
3. Insert up to `cycle_cap` pending actions, oldest email first. When more
   were waiting, pause the grant (`pause_over_cap`, the Worker's only grant
   write); the owner resumes it, and the rest wait for the next cycle.

The Worker only inserts action rows; the Executor rechecks and runs them.
Nothing here reaches Gmail. Commits once at the end.
Needs the owner's line-by-line review (CLAUDE.md: app/actions/).
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.actions.executor import facts_for
from app.actions.grants import pause_over_cap
from app.actions.policy import grant_key, grant_refusal
from app.db.models import Action, Grant, Message

# The action kind each grant kind becomes
ACTION_OF = {"mark_read": "mark_read", "archive": "archive", "label": "label_add"}


@dataclass
class QueueCounts:
    grants: int = 0
    queued: int = 0
    paused: int = 0
    # Refusal codes seen while selecting, by code
    skipped: dict[str, int] = field(default_factory=dict)


def active_grants(session: Session, now: datetime) -> list[Grant]:
    query = select(Grant).where(
        Grant.revoked_at.is_(None),
        Grant.paused_at.is_(None),
        Grant.expires_at > now,
    )
    return list(session.execute(query.order_by(Grant.created_at, Grant.id)).scalars())


def new_mail(session: Session, grant: Grant) -> list[Message]:
    """The account's emails received after the grant was created, oldest first."""
    query = select(Message).where(
        Message.account_id == grant.account_id,
        Message.received_at >= grant.created_at,
    )
    return list(session.execute(query.order_by(Message.received_at, Message.id)).scalars())


def has_action(session: Session, key: str) -> bool:
    query = select(Action.id).where(Action.idempotency_key == key)
    return session.execute(query).first() is not None


def target_of(msg: Message, kind: str, grant: Grant) -> dict[str, Any]:
    target: dict[str, Any] = {"gmail_id": msg.provider_msg_id}
    if kind == "label_add":
        target["label"] = grant.label
    return target


def wanted(
    session: Session, grant: Grant, now: datetime, counts: QueueCounts
) -> list[dict[str, Any]]:
    """The actions this grant allows now and does not have yet."""
    rows: list[dict[str, Any]] = []
    for msg in new_mail(session, grant):
        for grant_kind in sorted(grant.kinds):
            kind = ACTION_OF[grant_kind]
            key = grant_key(grant.account_id, msg.id, kind)
            if has_action(session, key):
                continue
            target = target_of(msg, kind, grant)
            facts = facts_for(session, grant, msg, 0, target.get("label"))
            reason = grant_refusal(facts, kind, now)
            if reason is not None:
                counts.skipped[reason] = counts.skipped.get(reason, 0) + 1
                continue
            rows.append(
                {
                    "kind": kind,
                    "account_id": grant.account_id,
                    "grant_id": grant.id,
                    "message_id": msg.id,
                    "target": target,
                    "idempotency_key": key,
                }
            )
    return rows


def enqueue(session: Session, now: datetime) -> QueueCounts:
    counts = QueueCounts()
    for grant in active_grants(session, now):
        counts.grants += 1
        rows = wanted(session, grant, now, counts)
        for row in rows[: grant.cycle_cap]:
            stmt = (
                insert(Action)
                .values(**row)
                .on_conflict_do_nothing(index_elements=["idempotency_key"])
            )
            session.execute(stmt)
            counts.queued += 1
        over = len(rows) > grant.cycle_cap
        if over and pause_over_cap(session, grant.id, now, len(rows)):
            counts.paused += 1
    session.commit()
    return counts
