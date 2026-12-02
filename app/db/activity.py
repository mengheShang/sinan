"""The home page's "Sinan did this" list (ADR 0022, decision 2; Issue #103).

Computed on read; nothing is stored for it. It lists the automatic actions
of the last 7 days that ran, failed or wait for the owner's confirmation,
newest first, from any source: a grant (ADR 0021, decision 5), a dismissed
notice's mark-read (decision 6), and later the calendar. Refused actions are
left out: a refusal is the policy working, and nothing reached the provider.

Undo actions are not listed on their own: each shows on the action it
reverts, as that action's undo state. An action offers Undo only when it
succeeded, its kind has an undo, and it has not been undone yet; the click
goes through app.actions.executor.request_undo, and the Executor runs it.

Paused grants that are still live are listed apart, so the owner sees why
a grant stopped and can resume it on the Grants page.

Reads only. Never returns an email body, only its subject and sender. A
calendar action has no email; it shows the title of the event it wrote.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from app.actions.policy import UNDO_OF
from app.db.models import Action, AuditEvent, Grant, Message, Proposal

WINDOW = timedelta(days=7)
SHOWN = ("succeeded", "failed", "needs_confirmation")


@dataclass(frozen=True)
class ActivityView:
    id: uuid.UUID
    kind: str
    status: str
    error: str | None
    # "grant", "notice" (a dismissed notice's mark-read) or "proposal"
    source: str
    grant_id: uuid.UUID | None
    grant_senders: list[str]
    grant_label: str | None
    subject: str | None
    sender: str | None
    at: datetime
    # The undo of this action, when one was asked for
    undo_id: uuid.UUID | None
    undo_status: str | None
    can_undo: bool
    # A calendar add Sinan could not confirm: the owner says whether it is there
    can_settle: bool


@dataclass(frozen=True)
class PausedGrant:
    id: uuid.UUID
    senders: list[str]
    paused_at: datetime
    # "over_cap" when the Worker paused it, else "owner"
    reason: str


def source_of(action: Action, proposal_kind: str | None) -> str:
    if action.grant_id is not None:
        return "grant"
    if proposal_kind == "mark_read":
        return "notice"
    return "proposal"


def subject_of(action: Action, message_subject: str | None) -> str | None:
    """What the line names: the email's subject, or for a calendar action
    (which has no email) the title of the event Sinan wrote."""
    if message_subject is not None or not action.kind.startswith("calendar_"):
        return message_subject
    fields = (action.target or {}).get("fields")
    summary = fields.get("summary") if isinstance(fields, dict) else None
    return summary if isinstance(summary, str) else None


def settleable(action: Action) -> bool:
    return action.kind == "calendar_create" and action.status == "needs_confirmation"


def recent_actions(session: Session, now: datetime) -> list[ActivityView]:
    undo = aliased(Action)
    when = func.coalesce(Action.finished_at, Action.started_at, Action.created_at)
    query = (
        select(Action, Message.subject, Message.from_addr, Grant, Proposal.kind, undo, when)
        .outerjoin(Message, Message.id == Action.message_id)
        .outerjoin(Grant, Grant.id == Action.grant_id)
        .outerjoin(Proposal, Proposal.id == Action.proposal_id)
        .outerjoin(undo, undo.undoes_action_id == Action.id)
        .where(
            Action.undoes_action_id.is_(None),
            Action.status.in_(SHOWN),
            when >= now - WINDOW,
        )
        .order_by(when.desc(), Action.id)
    )
    found: list[ActivityView] = []
    for action, subject, sender, grant, proposal_kind, reverted, at in session.execute(query).all():
        can_undo = action.status == "succeeded" and action.kind in UNDO_OF and reverted is None
        found.append(
            ActivityView(
                id=action.id,
                kind=action.kind,
                status=action.status,
                error=action.error,
                source=source_of(action, proposal_kind),
                grant_id=action.grant_id,
                grant_senders=list(grant.senders) if grant else [],
                grant_label=grant.label if grant else None,
                subject=subject_of(action, subject),
                sender=sender,
                at=at,
                undo_id=reverted.id if reverted else None,
                undo_status=reverted.status if reverted else None,
                can_undo=can_undo,
                can_settle=settleable(action),
            )
        )
    return found


def pause_reason(session: Session, grant_id: uuid.UUID) -> str:
    query = (
        select(AuditEvent.data)
        .where(AuditEvent.event_type == "grant.paused", AuditEvent.subject_id == grant_id)
        .order_by(AuditEvent.occurred_at.desc())
        .limit(1)
    )
    data = session.execute(query).scalar_one_or_none() or {}
    reason = data.get("reason")
    return reason if isinstance(reason, str) else "owner"


def paused_grants(session: Session, now: datetime) -> list[PausedGrant]:
    query = (
        select(Grant)
        .where(Grant.paused_at.is_not(None), Grant.revoked_at.is_(None), Grant.expires_at > now)
        .order_by(Grant.paused_at.desc())
    )
    found: list[PausedGrant] = []
    for grant in session.execute(query).scalars():
        paused_at = grant.paused_at
        if paused_at is None:
            continue
        found.append(
            PausedGrant(grant.id, list(grant.senders), paused_at, pause_reason(session, grant.id))
        )
    return found
