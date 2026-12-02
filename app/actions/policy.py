"""What the Executor may do, decided in pure code (ADR 0021, decisions 4, 5 and 9).

No database, no network and no clock of its own: the caller passes `now`.
Owner decisions of 2026-11-29 for Issue #99:

- After a crash, only label changes are run again; any other kind found
  "running" waits for the owner's confirmation.
- A temporary provider error is retried up to three attempts, about one
  and then five minutes apart. A permanent error fails at once.
- A read-back that disagrees with the intended result needs the owner's
  confirmation and is never retried on its own.
- The Executor enforces a grant's per-cycle cap when it rechecks; pausing
  the grant is Issue #102's.

Owner decisions of 2026-12-01 for Issue #107 (rule "B"), so that a grant
never acts on mail the owner needs to see, even if one covered every sender:

- A grant acts only on bulk mail (List-Unsubscribe, or Precedence bulk,
  list or junk). Personal mail and most injected mail carry neither.
- It acts only when the model read the email and its reply was valid with
  no item. Bulk mail from a granted sender is therefore sent to the model
  instead of being skipped (app.extraction.prefilter.decide); a failed,
  invalid or skipped extraction is never acted on.
"""

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parseaddr

from app.extraction.prefilter import domain_matches, domain_of, is_bulk
from app.extraction.trust import checked_domain, dmarc_aligned, gmail_checks

# Kinds that only add or remove a Gmail label: running one twice has the
# same effect as once, so they may be run again after a crash
REPEATABLE = frozenset(
    {"mark_read", "mark_unread", "label_add", "label_remove", "archive", "unarchive"}
)
# The token each kind uses
MAIL_KINDS = REPEATABLE
CALENDAR_KINDS = frozenset({"calendar_create", "calendar_update", "calendar_delete"})
TOKENLESS = frozenset({"unsubscribe"})
# Proposal kinds the Executor runs; item_update is applied by the API itself
ACTION_PROPOSALS = frozenset({"mark_read", "calendar_create", "calendar_update", "unsubscribe"})
# The kind that reverts each kind (decision 9). Unsubscribe has no undo.
UNDO_OF = {
    "mark_read": "mark_unread",
    "mark_unread": "mark_read",
    "label_add": "label_remove",
    "label_remove": "label_add",
    "archive": "unarchive",
    "unarchive": "archive",
    "calendar_create": "calendar_delete",
    "calendar_update": "calendar_update",
}

# The grant kind (grants.kinds) that allows each action kind
GRANT_KIND_OF = {"mark_read": "mark_read", "label_add": "label", "archive": "archive"}

MAX_ATTEMPTS = 3
# Wait after the first and second failed attempt
BACKOFF = (timedelta(minutes=1), timedelta(minutes=5))
# A "running" action older than this was left by a crash
LEASE = timedelta(minutes=5)


def purpose_of(kind: str) -> str | None:
    """The credentials.purpose whose token runs this kind, or None for a kind
    that calls no Google API (unsubscribe, Issue #106)."""
    if kind in TOKENLESS:
        return None
    if kind in CALENDAR_KINDS:
        return "calendar"
    return "write"


# ---- Idempotency keys ----


def digest(parts: Mapping[str, str]) -> str:
    text = json.dumps(dict(parts), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def proposal_key(proposal_id: uuid.UUID, kind: str) -> str:
    """One action per approved proposal."""
    return digest({"source": "proposal", "proposal": str(proposal_id), "kind": kind})


def grant_key(account_id: uuid.UUID, message_id: uuid.UUID, kind: str) -> str:
    """One action of a kind per email, whichever grant asks for it."""
    parts = {"source": "grant", "account": str(account_id), "message": str(message_id)}
    return digest({**parts, "kind": kind})


def undo_key(action_id: uuid.UUID) -> str:
    """One undo per action."""
    return digest({"source": "undo", "action": str(action_id)})


# ---- Retries ----


def retry_after(attempts: int, failed_at: datetime) -> datetime | None:
    """When a transiently failed action may run again, or None when it has
    used all its attempts and fails."""
    if attempts >= MAX_ATTEMPTS:
        return None
    wait = BACKOFF[min(attempts, len(BACKOFF)) - 1]
    return failed_at + wait


def after_crash(kind: str) -> str:
    """Where a "running" action left by a crash goes: back to pending only
    when running it again is harmless."""
    return "pending" if kind in REPEATABLE else "needs_confirmation"


# ---- Grant checks (decision 5) ----


@dataclass(frozen=True)
class GrantFacts:
    """Everything the recheck needs, read fresh right before acting."""

    revoked: bool
    paused: bool
    expires_at: datetime
    kinds: frozenset[str]
    senders: frozenset[str]
    cap: int
    # Actions this grant already ran or is running in the current cycle
    used: int
    # The email the action is for
    from_addr: str | None
    headers: Mapping[str, str]
    # The model read the email and its reply was valid (an "ok" run): a
    # failed, invalid or prefilter-skipped email does not count (Issue #107)
    extracted: bool
    # The email produced an item of any kind or status
    has_items: bool
    # A grant acts only on mail received after it was created (owner,
    # 2026-12-01); None when the email is unknown
    received_at: datetime | None = None
    created_at: datetime | None = None
    # The grant's label, and the label the action would apply
    label: str | None = None
    target_label: str | None = None


def sender_address(from_addr: str | None) -> str | None:
    address = parseaddr(from_addr or "")[1].lower()
    return address if "@" in address else None


def from_domain_authenticated(headers: Mapping[str, str], sender: str) -> bool:
    """DMARC passed for the From domain, or a DKIM pass aligned with it, and
    DMARC did not fail (decision 5; the check ADR 0010 uses, without its
    trust list)."""
    checks = gmail_checks(headers)
    if checks is None:
        return False
    if any(c.method == "dmarc" and c.result == "fail" for c in checks):
        return False
    domain = domain_of(sender)
    if dmarc_aligned(checks, domain):
        return True
    for check in checks:
        if check.method != "dkim":
            continue
        signed = checked_domain(check)
        if signed is not None and domain_matches(domain, frozenset({signed.lower()})):
            return True
    return False


def grant_refusal(facts: GrantFacts, kind: str, now: datetime) -> str | None:
    """Why the grant may not run this action now, or None when it may."""
    if facts.revoked:
        return "grant_revoked"
    if facts.paused:
        return "grant_paused"
    if now >= facts.expires_at:
        return "grant_expired"
    if GRANT_KIND_OF.get(kind) not in facts.kinds:
        return "kind_not_granted"
    sender = sender_address(facts.from_addr)
    if sender is None or sender not in facts.senders:
        return "sender_not_granted"
    if not from_domain_authenticated(facts.headers, sender):
        return "sender_not_authenticated"
    if facts.received_at is None or facts.created_at is None:
        return "before_grant"
    if facts.received_at < facts.created_at:
        return "before_grant"
    if kind == "label_add" and facts.target_label != facts.label:
        return "label_not_granted"
    if not is_bulk(facts.headers):
        return "not_bulk"
    if not facts.extracted:
        return "not_extracted"
    if facts.has_items:
        return "email_has_items"
    if facts.used >= facts.cap:
        return "cap_reached"
    return None
