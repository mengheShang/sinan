"""Standing grants: what the owner may set, and the Worker's one change (ADR 0021,
decision 5, amended 2026-12-01; Issue #102).

The owner, signed in to the Dashboard, is the only one who creates, pauses,
resumes or revokes a grant (`create`, `pause`, `resume`, `revoke`; called
only from apps/api/grants.py). No model output reaches these functions.

The Worker's only grant write is `pause_over_cap`: it sets `paused_at` when a
grant had more matching emails than its cap in one cycle. It never creates,
resumes, revokes or widens a grant; scripts/forbidden_api.py fails CI if any
Worker code tries to. The migration 0009 trigger keeps a grant's scope fixed
and a revoke final whoever writes.

Every change writes an audit event with IDs and codes only. Functions here
do not commit; the caller does.
Needs the owner's line-by-line review (CLAUDE.md: app/actions/).
"""

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import GRANT_KINDS, MAX_CYCLE_CAP, Account, AuditEvent, Grant
from app.providers.gmail_write import is_sinan_label

MAX_DAYS = 90
MAX_SENDERS = 50
# An exact address: something@domain.tld, lowercase, no spaces or wildcards
ADDRESS = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+$")


class GrantError(ValueError):
    """The owner's request is refused; `code` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class GrantRequest:
    account_id: uuid.UUID
    senders: list[str]
    kinds: list[str]
    days: int
    label: str | None = None
    cycle_cap: int = MAX_CYCLE_CAP


def clean_senders(senders: list[str]) -> list[str]:
    """Exact lowercase addresses, deduplicated in order. Refuses domains,
    wildcards and anything that is not one address."""
    found: list[str] = []
    for raw in senders:
        address = raw.strip().lower()
        if not ADDRESS.match(address):
            raise GrantError("bad_sender")
        if address not in found:
            found.append(address)
    if not found or len(found) > MAX_SENDERS:
        raise GrantError("bad_senders")
    return found


def checked(request: GrantRequest) -> tuple[list[str], list[str], str | None]:
    senders = clean_senders(request.senders)
    kinds = sorted(set(request.kinds))
    if not kinds or not set(kinds) <= set(GRANT_KINDS):
        raise GrantError("bad_kinds")
    label = request.label
    if "label" in kinds:
        if label is None or not is_sinan_label(label):
            raise GrantError("bad_label")
    elif label is not None:
        raise GrantError("label_without_kind")
    if not 1 <= request.days <= MAX_DAYS:
        raise GrantError("bad_days")
    if not 1 <= request.cycle_cap <= MAX_CYCLE_CAP:
        raise GrantError("bad_cap")
    return senders, kinds, label


def audit(
    grant: Grant, event: str, actor: str, data: dict[str, object] | None = None
) -> AuditEvent:
    fields: dict[str, object] = {"kinds": list(grant.kinds), "senders": len(grant.senders)}
    return AuditEvent(
        event_type=f"grant.{event}",
        actor=actor,
        account_id=grant.account_id,
        subject_type="grant",
        subject_id=grant.id,
        data={**fields, **(data or {})},
    )


def create(session: Session, request: GrantRequest, now: datetime) -> Grant:
    """A new grant for one account. The owner's request only."""
    if session.get(Account, request.account_id) is None:
        raise GrantError("unknown_account")
    senders, kinds, label = checked(request)
    grant = Grant(
        account_id=request.account_id,
        senders=senders,
        kinds=kinds,
        label=label,
        cycle_cap=request.cycle_cap,
        expires_at=now + timedelta(days=request.days),
    )
    session.add(grant)
    session.flush()
    session.add(audit(grant, "created", "user", {"days": request.days, "cap": request.cycle_cap}))
    return grant


def locked(session: Session, grant_id: uuid.UUID) -> Grant:
    query = select(Grant).where(Grant.id == grant_id).with_for_update()
    grant = session.execute(query).scalar_one_or_none()
    if grant is None:
        raise GrantError("unknown_grant")
    if grant.revoked_at is not None:
        raise GrantError("revoked")
    return grant


def pause(session: Session, grant_id: uuid.UUID, now: datetime) -> Grant:
    grant = locked(session, grant_id)
    if grant.paused_at is None:
        grant.paused_at = now
        session.add(audit(grant, "paused", "user"))
    return grant


def resume(session: Session, grant_id: uuid.UUID) -> Grant:
    grant = locked(session, grant_id)
    if grant.paused_at is not None:
        grant.paused_at = None
        session.add(audit(grant, "resumed", "user"))
    return grant


def revoke(session: Session, grant_id: uuid.UUID, now: datetime) -> Grant:
    """Final: a revoked grant never acts again, and cannot be changed."""
    grant = locked(session, grant_id)
    grant.revoked_at = now
    session.add(audit(grant, "revoked", "user"))
    return grant


def pause_over_cap(session: Session, grant_id: uuid.UUID, now: datetime, waiting: int) -> bool:
    """The Worker's one grant write: pause a grant that had more matching
    emails than its cap this cycle. Sets `paused_at` only. Returns whether
    it paused (False when the grant is already paused or revoked)."""
    query = select(Grant).where(Grant.id == grant_id).with_for_update()
    grant = session.execute(query).scalar_one_or_none()
    if grant is None or grant.paused_at is not None or grant.revoked_at is not None:
        return False
    grant.paused_at = now
    session.add(audit(grant, "paused", "worker", {"reason": "over_cap", "waiting": waiting}))
    return True
