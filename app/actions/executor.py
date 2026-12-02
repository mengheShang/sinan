"""Run approved and granted actions, exactly once (ADR 0021, decisions 4, 5 and 9).

Executor only. The Executor opens no port: approving only changes rows, and
it polls for work. Each tick:

1. `recover`: an action left "running" by a crash goes back to pending when
   repeating it is harmless (label changes), else to needs_confirmation.
2. `materialize`: each approved proposal of an action kind that has no
   action yet gets one, with a deterministic idempotency key. The key is
   unique, so the same proposal never gets two actions.
3. `claim` and `run_one`, one action at a time, oldest first, claimed with
   SELECT ... FOR UPDATE SKIP LOCKED.

`run_one`, for one action:

- Recheck its source right before acting: a proposal must still be
  approved, unexpired, unchanged (`payload_hash`) and, when it is about an
  item, based on the item's current version; a grant must pass
  app.actions.policy.grant_refusal; an undo needs its original to have
  succeeded. A calendar action must write to the account's Sinan
  calendar; an unsubscribe must pass the one-click check again
  (app.actions.unsubscribe.recheck). Any refusal is recorded and nothing
  is called.
- Mark it running and commit, so the row exists before the external call.
- Get an access token (unsubscribe needs none), read what an undo needs
  (once), make the call, and read the result back.
- Record succeeded, failed, needs_confirmation or a retry, with an audit
  event holding IDs and codes only. A succeeded proposal becomes executed.

`request_undo` creates an undo: an action of its own with its own key.

Owner decisions of 2026-11-29 are in app/actions/policy.py. Functions here
commit; each step is its own transaction so a crash loses at most one step.
Needs the owner's line-by-line review (CLAUDE.md: app/actions/).
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import SecretStr
from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.actions import unsubscribe
from app.actions.policy import (
    ACTION_PROPOSALS,
    CALENDAR_KINDS,
    LEASE,
    UNDO_OF,
    GrantFacts,
    after_crash,
    grant_refusal,
    proposal_key,
    purpose_of,
    retry_after,
    undo_key,
)
from app.db.models import (
    Account,
    Action,
    AuditEvent,
    ExtractionRun,
    Grant,
    ItemVersion,
    Message,
    Proposal,
)
from app.items.changes import current_version
from app.proposals import payload_hash
from app.providers.actions import ActionError, ActionProvider, TokenSource, UncertainError
from app.providers.oauth import OAuthError, ReauthRequiredError

log = logging.getLogger("sinan.executor.actions")

ACTOR = "executor"
# What a kind that needs no Google token (unsubscribe) is given instead
NO_TOKEN = SecretStr("")
# Statuses that count toward a grant's cap in the current cycle
COUNTED = ("running", "succeeded", "needs_confirmation")


@dataclass(frozen=True)
class Deps:
    provider: ActionProvider
    tokens: TokenSource
    # The Worker's sync interval: the window a grant's cap counts in
    cycle: timedelta = timedelta(minutes=15)


def audit(action: Action, event: str, data: dict[str, Any] | None = None) -> AuditEvent:
    fields: dict[str, Any] = {
        "kind": action.kind,
        "status": action.status,
        "attempts": action.attempts,
        "proposal_id": str(action.proposal_id) if action.proposal_id else None,
        "grant_id": str(action.grant_id) if action.grant_id else None,
        "undoes": str(action.undoes_action_id) if action.undoes_action_id else None,
        "error": action.error,
    }
    return AuditEvent(
        event_type=f"action.{event}",
        actor=ACTOR,
        account_id=action.account_id,
        subject_type="action",
        subject_id=action.id,
        data={**fields, **(data or {})},
    )


# ---- Recovering from a crash ----


def recover(session: Session, now: datetime) -> int:
    """Settle actions left running longer than the lease. Commits."""
    query = (
        select(Action)
        .where(Action.status == "running", Action.started_at < now - LEASE)
        .with_for_update(skip_locked=True)
    )
    found = list(session.execute(query).scalars())
    for action in found:
        action.status = after_crash(action.kind)
        action.error = "interrupted"
        action.finished_at = now
        session.add(audit(action, "interrupted"))
    session.commit()
    return len(found)


# ---- Turning approvals into actions ----


def action_for(proposal: Proposal) -> dict[str, Any] | None:
    """The action row's fields from an approved proposal, or None when the
    payload lacks what every action proposal must carry: `account_id` and
    a `target` object (the convention Issues #101, #104 and #106 follow)."""
    payload = proposal.payload
    account = payload.get("account_id")
    target = payload.get("target")
    if not isinstance(account, str) or not isinstance(target, dict):
        return None
    try:
        account_id = uuid.UUID(account)
    except ValueError:
        return None
    return {
        "kind": proposal.kind,
        "account_id": account_id,
        "proposal_id": proposal.id,
        "message_id": proposal.message_id,
        "item_id": proposal.item_id,
        "target": target,
        "idempotency_key": proposal_key(proposal.id, proposal.kind),
    }


def materialize(session: Session) -> int:
    """Give each approved action proposal its one action. Commits."""
    has_action = exists().where(Action.proposal_id == Proposal.id)
    query = select(Proposal).where(
        Proposal.kind.in_(ACTION_PROPOSALS),
        Proposal.status == "approved",
        ~has_action,
    )
    made = 0
    for proposal in session.execute(query).scalars():
        fields = action_for(proposal)
        if fields is None:
            log.warning("Approved proposal has no account or target; skipped")
            continue
        stmt = (
            insert(Action)
            .values(**fields)
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(Action.id)
        )
        if session.execute(stmt).first() is not None:
            made += 1
    session.commit()
    return made


# ---- Claiming ----


def ready(action: Action, now: datetime) -> bool:
    """A new action, or a retry whose wait has passed."""
    if action.attempts == 0 or action.finished_at is None:
        return True
    after = retry_after(action.attempts, action.finished_at)
    return after is not None and now >= after


def claim(session: Session, now: datetime) -> Action | None:
    """The oldest pending action that may run now, locked for this session."""
    query = (
        select(Action)
        .where(Action.status == "pending")
        .order_by(Action.created_at, Action.id)
        .with_for_update(skip_locked=True)
        .limit(50)
    )
    for action in session.execute(query).scalars():
        if ready(action, now):
            return action
    session.rollback()
    return None


# ---- Rechecks ----


def proposal_refusal(session: Session, action: Action, now: datetime) -> str | None:
    proposal = session.get(Proposal, action.proposal_id, with_for_update=True)
    if proposal is None:
        return "proposal_missing"
    if proposal.status != "approved":
        return f"proposal_{proposal.status}"
    if now >= proposal.expires_at:
        return "proposal_expired"
    if payload_hash(proposal.payload) != proposal.payload_hash:
        return "payload_mismatch"
    if proposal.payload.get("target") != action.target:
        return "payload_mismatch"
    item_id, base = proposal.item_id, proposal.base_version
    if item_id is not None and base is not None and current_version(session, item_id) != base:
        return "proposal_superseded"
    return None


def grant_facts(
    session: Session, action: Action, grant: Grant, now: datetime, cycle: timedelta
) -> GrantFacts:
    msg = session.get(Message, action.message_id) if action.message_id else None
    used = actions_in_cycle(session, grant.id, now, cycle)
    return facts_for(session, grant, msg, used, action.target.get("label"))


def facts_for(
    session: Session,
    grant: Grant,
    msg: Message | None,
    used: int,
    target_label: str | None,
) -> GrantFacts:
    """Everything grant_refusal needs about one grant and one email, read
    fresh. Shared by this recheck and the Worker's selection
    (app/actions/grant_queue.py), so both apply the same policy."""
    extracted = False
    has_items = False
    if msg is not None:
        # Only a valid reply counts: a failed, invalid or skipped run leaves
        # the email unread by the model (Issue #107)
        run = select(ExtractionRun.id).where(
            ExtractionRun.message_id == msg.id, ExtractionRun.status == "ok"
        )
        run = run.limit(1)
        extracted = session.execute(run).first() is not None
        made = select(ItemVersion.id).where(ItemVersion.message_id == msg.id).limit(1)
        has_items = session.execute(made).first() is not None
    return GrantFacts(
        revoked=grant.revoked_at is not None,
        paused=grant.paused_at is not None,
        expires_at=grant.expires_at,
        kinds=frozenset(grant.kinds),
        senders=frozenset(grant.senders),
        cap=grant.cycle_cap,
        used=used,
        from_addr=msg.from_addr if msg else None,
        headers=(msg.headers or {}) if msg else {},
        extracted=extracted,
        has_items=has_items,
        received_at=msg.received_at if msg else None,
        created_at=grant.created_at,
        label=grant.label,
        target_label=target_label,
    )


def actions_in_cycle(session: Session, grant_id: uuid.UUID, now: datetime, cycle: timedelta) -> int:
    """Actions this grant ran or is running within the last `cycle`."""
    query = select(func.count()).where(
        Action.grant_id == grant_id,
        Action.status.in_(COUNTED),
        Action.started_at >= now - cycle,
    )
    return int(session.execute(query).scalar_one())


def calendar_refusal(session: Session, action: Action) -> str | None:
    """A calendar action may only write to its account's configured Sinan
    calendar (ADR 0021, decision 3; migration 0013), whatever its source."""
    account = session.get(Account, action.account_id)
    configured = account.calendar_id if account is not None else None
    if configured is None or action.target.get("calendar_id") != configured:
        return "calendar_not_allowed"
    return None


def recheck(session: Session, action: Action, now: datetime, cycle: timedelta) -> str | None:
    """Why the action may not run now, or None. Reads everything fresh."""
    if action.kind in CALENDAR_KINDS:
        refusal = calendar_refusal(session, action)
        if refusal is not None:
            return refusal
    if action.kind == "unsubscribe":
        refusal = unsubscribe.recheck(session, action)
        if refusal is not None:
            return refusal
    if action.undoes_action_id is not None:
        original = session.get(Action, action.undoes_action_id)
        if original is None or original.status != "succeeded":
            return "original_not_done"
        return None
    if action.proposal_id is not None:
        return proposal_refusal(session, action, now)
    grant = session.get(Grant, action.grant_id, with_for_update=True)
    if grant is None:
        return "grant_missing"
    facts = grant_facts(session, action, grant, now, cycle)
    return grant_refusal(facts, action.kind, now)


# ---- Running ----


def finish(session: Session, action: Action, status: str, now: datetime, error: str | None) -> str:
    action.status = status
    action.error = error
    action.finished_at = now
    session.add(audit(action, status))
    if status == "succeeded" and action.proposal_id is not None:
        proposal = session.get(Proposal, action.proposal_id, with_for_update=True)
        if proposal is not None and proposal.status == "approved":
            proposal.status = "executed"
            data = {"from": "approved", "to": "executed", "action_id": str(action.id)}
            session.add(
                AuditEvent(
                    event_type="proposal.executed",
                    actor=ACTOR,
                    subject_type="proposal",
                    subject_id=proposal.id,
                    data=data,
                )
            )
    session.commit()
    return status


def retry_or_fail(session: Session, action: Action, now: datetime, code: str) -> str:
    """A transient failure: back to pending while attempts remain."""
    if retry_after(action.attempts, now) is None:
        return finish(session, action, "failed", now, code)
    action.status = "pending"
    action.error = code
    action.finished_at = now
    session.add(audit(action, "retry"))
    session.commit()
    return "pending"


def call(session: Session, action: Action, deps: Deps) -> tuple[bool, dict[str, Any]]:
    """Token, undo data (once), the write and its read-back. Raises the
    provider's and the token source's errors."""
    purpose = purpose_of(action.kind)
    token = NO_TOKEN
    if purpose is not None:
        token = deps.tokens.access_token(action.account_id, purpose)
    target = dict(action.target)
    if action.undo_payload is None and action.kind in UNDO_OF:
        action.undo_payload = deps.provider.before(action.kind, target, token)
        session.commit()
    result = deps.provider.run(action.kind, target, token)
    ok = deps.provider.read_back(action.kind, target, token)
    return ok, result


def run_one(session: Session, action: Action, deps: Deps, now: datetime) -> str:
    """Recheck, then run one claimed action. Returns its new status."""
    reason = recheck(session, action, now, deps.cycle)
    if reason is not None:
        return finish(session, action, "refused", now, reason)
    action.status = "running"
    action.attempts += 1
    action.started_at = now
    action.error = None
    session.add(audit(action, "running"))
    # The row says "running" before anything leaves this process
    session.commit()
    try:
        ok, result = call(session, action, deps)
    except ReauthRequiredError as exc:
        return finish(session, action, "failed", now, f"needs_reauth:{exc}")
    except OAuthError:
        return retry_or_fail(session, action, now, "token_error")
    except UncertainError as exc:
        # It may have taken effect: never retried, the owner confirms it
        return finish(session, action, "needs_confirmation", now, exc.code)
    except ActionError as exc:
        if exc.transient:
            return retry_or_fail(session, action, now, exc.code)
        return finish(session, action, "failed", now, exc.code)
    action.result = result
    if not ok:
        return finish(session, action, "needs_confirmation", now, "readback_mismatch")
    return finish(session, action, "succeeded", now, None)


def tick(session: Session, deps: Deps, now: datetime, limit: int = 20) -> dict[str, int]:
    """One poll: recover, materialize, then run up to `limit` actions."""
    counts: dict[str, int] = {"recovered": recover(session, now)}
    counts["materialized"] = materialize(session)
    for _ in range(limit):
        action = claim(session, now)
        if action is None:
            break
        status = run_one(session, action, deps, now)
        counts[status] = counts.get(status, 0) + 1
    return counts


# ---- Undo ----


class NotUndoable(Exception):
    """The action has not succeeded, or its kind has no undo."""


def undo_target(original: Action) -> dict[str, Any]:
    """Where the undo writes: the same email, or the event the original
    created, or the event's old fields (decision 9)."""
    target = dict(original.target)
    if original.kind == "calendar_create":
        result = original.result or {}
        return {"calendar_id": target.get("calendar_id"), "event_id": result.get("event_id")}
    if original.kind == "calendar_update":
        before = original.undo_payload or {}
        return {**target, "fields": before.get("fields", {})}
    return target


def request_undo(session: Session, action_id: uuid.UUID) -> Action:
    """Create the undo of a succeeded action, or return the one that exists.

    The owner's click is the authority (decision 9). Commits.
    """
    original = session.get(Action, action_id)
    if original is None or original.status != "succeeded" or original.kind not in UNDO_OF:
        raise NotUndoable(str(action_id))
    key = undo_key(original.id)
    stmt = (
        insert(Action)
        .values(
            kind=UNDO_OF[original.kind],
            account_id=original.account_id,
            undoes_action_id=original.id,
            message_id=original.message_id,
            item_id=original.item_id,
            target=undo_target(original),
            idempotency_key=key,
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    session.execute(stmt)
    undo = session.execute(select(Action).where(Action.idempotency_key == key)).scalar_one()
    session.add(audit(undo, "undo_requested", {"actor": "user"}))
    session.commit()
    return undo
