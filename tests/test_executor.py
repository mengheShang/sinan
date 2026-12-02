"""The Executor core (ADR 0021, decisions 4, 5 and 9; Issue #99).

Integration tests against a throwaway Postgres, with FakeActions and
FakeTokens only. Every address, ID and token is fictional.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.actions.executor import Deps, NotUndoable, recover, request_undo, tick
from app.actions.policy import (
    after_crash,
    from_domain_authenticated,
    grant_key,
    proposal_key,
    retry_after,
    undo_key,
)
from app.actions.tokens import SealedTokens
from app.db.models import (
    Account,
    Action,
    AuditEvent,
    Credential,
    ExtractionRun,
    Grant,
    Item,
    ItemVersion,
    Message,
    Proposal,
)
from app.extraction.prompt import PROMPT_HASH, PROMPT_VERSION
from app.proposals import payload_hash
from app.providers.actions import ActionError
from app.providers.demo_data import gmail_auth
from app.providers.fakes import FakeActions, FakeOAuth, FakeTokens
from app.providers.oauth import ReauthRequiredError
from app.sealing import Opener, Sealer, generate_pair
from evals.unsubscribe import load as load_unsubscribe

SENDER = "news@lists.example.org"
GMAIL_ID = "fakegmail0001"
BULK = {"List-Unsubscribe": "<mailto:unsub@lists.example.org>"}


# ---- Policy (pure) ----


def test_keys_are_deterministic_and_distinct() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    assert proposal_key(a, "mark_read") == proposal_key(a, "mark_read")
    assert proposal_key(a, "mark_read") != proposal_key(b, "mark_read")
    assert grant_key(a, b, "archive") != grant_key(a, b, "mark_read")
    assert undo_key(a) != proposal_key(a, "mark_read")
    assert len(undo_key(a)) == 64


def test_retries_back_off_then_stop() -> None:
    t = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    assert retry_after(1, t) == t + timedelta(minutes=1)
    assert retry_after(2, t) == t + timedelta(minutes=5)
    assert retry_after(3, t) is None


@pytest.mark.parametrize(
    ("kind", "where"),
    [
        ("mark_read", "pending"),
        ("label_remove", "pending"),
        ("archive", "pending"),
        ("calendar_create", "needs_confirmation"),
        ("calendar_update", "needs_confirmation"),
        ("calendar_delete", "needs_confirmation"),
        ("unsubscribe", "needs_confirmation"),
    ],
)
def test_after_a_crash_only_label_changes_repeat(kind: str, where: str) -> None:
    assert after_crash(kind) == where


def test_sender_authentication() -> None:
    headers = {"Authentication-Results": gmail_auth(SENDER)}
    assert from_domain_authenticated(headers, SENDER)
    assert not from_domain_authenticated({}, SENDER)
    spoofed = {"Authentication-Results": gmail_auth("someone@other.example.net")}
    assert not from_domain_authenticated(spoofed, SENDER)
    failed = {"Authentication-Results": gmail_auth(SENDER).replace("dmarc=pass", "dmarc=fail")}
    assert not from_domain_authenticated(failed, SENDER)


# ---- Database ----

db = pytest.mark.db


@pytest.fixture
def session(conn: Connection) -> Session:
    return Session(bind=conn, join_transaction_mode="create_savepoint")


@pytest.fixture
def now() -> datetime:
    # Grants get the real transaction time as created_at (migration 0009)
    return datetime.now(UTC)


@pytest.fixture
def fake() -> FakeActions:
    return FakeActions()


@pytest.fixture
def tokens() -> FakeTokens:
    return FakeTokens()


@pytest.fixture
def deps(fake: FakeActions, tokens: FakeTokens) -> Deps:
    return Deps(fake, tokens)


# A configured Sinan calendar (migration 0013); calendar actions need it
CAL = "fakesinan@group.calendar.google.com"


def account(session: Session, calendar: bool = False) -> uuid.UUID:
    row = Account(provider="gmail", email="student@example.edu", role="personal")
    row.calendar_id = CAL if calendar else None
    session.add(row)
    session.flush()
    return row.id


def message(
    session: Session,
    account_id: uuid.UUID,
    now: datetime,
    sender: str = SENDER,
    extracted: bool = True,
    auth: bool = True,
) -> Message:
    msg = Message(
        account_id=account_id,
        provider_msg_id=GMAIL_ID,
        # After any grant made in the test (grants act only on newer mail)
        received_at=now + timedelta(seconds=1),
        sent_at=now + timedelta(seconds=1),
        from_addr=f"Lists <{sender}>",
        subject="Weekly digest",
        # Bulk mail: a grant acts on nothing else (Issue #107)
        headers={"Authentication-Results": gmail_auth(sender), **BULK} if auth else BULK,
        label_ids=["INBOX", "UNREAD"],
        body_text="A fictional newsletter.",
    )
    session.add(msg)
    session.flush()
    if extracted:
        run = ExtractionRun(
            message_id=msg.id,
            prompt_version=PROMPT_VERSION,
            prompt_hash=PROMPT_HASH,
            model="fake-extractor",
            status="ok",
        )
        session.add(run)
        session.flush()
    session.commit()
    return msg


def approved(session: Session, msg: Message, now: datetime, kind: str = "mark_read") -> Proposal:
    payload = {"account_id": str(msg.account_id), "target": {"gmail_id": GMAIL_ID}}
    proposal = Proposal(
        kind=kind,
        message_id=msg.id,
        payload=payload,
        payload_hash=payload_hash(payload),
        status="approved",
        decided_at=now,
        expires_at=now + timedelta(days=3),
    )
    session.add(proposal)
    session.commit()
    return proposal


def grant(session: Session, account_id: uuid.UUID, now: datetime, **values: object) -> Grant:
    fields: dict[str, object] = {
        "account_id": account_id,
        "senders": [SENDER],
        "kinds": ["mark_read", "archive"],
        "expires_at": now + timedelta(days=30),
    }
    fields.update(values)
    row = Grant(**fields)
    session.add(row)
    session.commit()
    return row


def grant_action(session: Session, g: Grant, msg: Message, kind: str = "mark_read") -> Action:
    action = Action(
        kind=kind,
        account_id=g.account_id,
        grant_id=g.id,
        message_id=msg.id,
        target={"gmail_id": GMAIL_ID},
        idempotency_key=grant_key(g.account_id, msg.id, kind),
    )
    session.add(action)
    session.commit()
    return action


def actions(session: Session) -> list[Action]:
    session.expire_all()
    return list(session.execute(sa.select(Action).order_by(Action.created_at)).scalars())


def events(session: Session, kind: str) -> list[AuditEvent]:
    query = sa.select(AuditEvent).where(AuditEvent.event_type == kind)
    return list(session.execute(query).scalars())


# ---- Exactly once ----


@db
def test_an_approved_proposal_runs_once(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    proposal = approved(session, msg, now)
    first = tick(session, deps, now)
    second = tick(session, deps, now + timedelta(minutes=1))
    assert first["succeeded"] == 1
    assert second.get("succeeded", 0) == 0
    (action,) = actions(session)
    assert action.status == "succeeded"
    assert action.idempotency_key == proposal_key(proposal.id, "mark_read")
    assert fake.writes == [("mark_read", GMAIL_ID)]
    assert "UNREAD" not in fake.labels[GMAIL_ID]
    session.refresh(proposal)
    assert proposal.status == "executed"


@db
def test_a_second_row_for_the_same_key_is_refused(session: Session, now: datetime) -> None:
    msg = message(session, account(session), now)
    proposal = approved(session, msg, now)
    key = proposal_key(proposal.id, "mark_read")
    row = {
        "kind": "mark_read",
        "account_id": msg.account_id,
        "proposal_id": proposal.id,
        "target": {"gmail_id": GMAIL_ID},
        "idempotency_key": key,
    }
    session.add(Action(**row))
    session.commit()
    with pytest.raises(sa.exc.IntegrityError), session.begin_nested():
        session.add(Action(**row))
        session.flush()


@db
def test_every_action_traces_to_source_and_result(
    session: Session, deps: Deps, now: datetime
) -> None:
    msg = message(session, account(session), now)
    proposal = approved(session, msg, now)
    tick(session, deps, now)
    (action,) = actions(session)
    assert (action.proposal_id, action.message_id) == (proposal.id, msg.id)
    assert action.undo_payload == {"labels": ["INBOX", "UNREAD"]}
    assert action.result == {}
    assert (action.started_at, action.finished_at) == (now, now)
    trail = [e.event_type for e in session.execute(sa.select(AuditEvent)).scalars()]
    assert trail.count("action.running") == 1
    assert trail.count("action.succeeded") == 1
    assert trail.count("proposal.executed") == 1
    for event in events(session, "action.succeeded"):
        assert event.subject_id == action.id
        assert "newsletter" not in str(event.data)


# ---- Proposal rechecks ----


@db
def test_a_changed_payload_is_refused(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    proposal = approved(session, msg, now)
    payload = {**proposal.payload, "target": {"gmail_id": "someoneelse"}}
    session.execute(sa.text("ALTER TABLE proposals DISABLE TRIGGER USER"))
    session.execute(sa.update(Proposal).where(Proposal.id == proposal.id).values(payload=payload))
    session.execute(sa.text("ALTER TABLE proposals ENABLE TRIGGER USER"))
    session.commit()
    tick(session, deps, now)
    (action,) = actions(session)
    assert (action.status, action.error) == ("refused", "payload_mismatch")
    assert fake.writes == []


@db
def test_an_expired_proposal_is_refused(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    approved(session, msg, now)
    tick(session, deps, now + timedelta(days=4))
    (action,) = actions(session)
    assert (action.status, action.error) == ("refused", "proposal_expired")
    assert fake.writes == []


@db
@pytest.mark.parametrize("status", ["rejected", "pending"])
def test_a_proposal_not_approved_never_runs(
    session: Session, deps: Deps, fake: FakeActions, now: datetime, status: str
) -> None:
    msg = message(session, account(session), now)
    payload = {"account_id": str(msg.account_id), "target": {"gmail_id": GMAIL_ID}}
    proposal = Proposal(
        kind="mark_read",
        message_id=msg.id,
        payload=payload,
        payload_hash=payload_hash(payload),
        status=status,
        decided_at=now if status == "rejected" else None,
        expires_at=now + timedelta(days=3),
    )
    session.add(proposal)
    session.commit()
    tick(session, deps, now)
    assert actions(session) == []
    # Even an action row made by hand is refused on recheck
    session.add(
        Action(
            kind="mark_read",
            account_id=msg.account_id,
            proposal_id=proposal.id,
            target=payload["target"],
            idempotency_key=proposal_key(proposal.id, "mark_read"),
        )
    )
    session.commit()
    tick(session, deps, now)
    (action,) = actions(session)
    assert (action.status, action.error) == ("refused", f"proposal_{status}")
    assert fake.writes == []


@db
def test_a_proposal_without_account_or_target_is_skipped(
    session: Session, deps: Deps, now: datetime
) -> None:
    msg = message(session, account(session), now)
    payload = {"target": {"gmail_id": GMAIL_ID}}
    session.add(
        Proposal(
            kind="mark_read",
            message_id=msg.id,
            payload=payload,
            payload_hash=payload_hash(payload),
            status="approved",
            decided_at=now,
            expires_at=now + timedelta(days=3),
        )
    )
    session.commit()
    assert tick(session, deps, now)["materialized"] == 0
    assert actions(session) == []


# ---- Grant rechecks ----


@db
def test_a_granted_action_runs(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    acct = account(session)
    msg = message(session, acct, now)
    g = grant(session, acct, now)
    grant_action(session, g, msg, "archive")
    tick(session, deps, now)
    (action,) = actions(session)
    assert action.status == "succeeded"
    assert "INBOX" not in fake.labels[GMAIL_ID]


@db
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"revoked_at": "now"}, "grant_revoked"),
        ({"paused_at": "now"}, "grant_paused"),
        ({"kinds": ["archive"]}, "kind_not_granted"),
        ({"senders": ["other@lists.example.org"]}, "sender_not_granted"),
    ],
)
def test_a_grant_that_no_longer_allows_it_is_refused(
    session: Session,
    deps: Deps,
    fake: FakeActions,
    now: datetime,
    change: dict[str, object],
    reason: str,
) -> None:
    acct = account(session)
    msg = message(session, acct, now)
    values = {k: (now if v == "now" else v) for k, v in change.items()}
    if "revoked_at" in values or "paused_at" in values:
        g = grant(session, acct, now)
        grant_action(session, g, msg)
        session.execute(sa.update(Grant).where(Grant.id == g.id).values(**values))
        session.commit()
    else:
        g = grant(session, acct, now, **values)
        grant_action(session, g, msg)
    tick(session, deps, now)
    (action,) = actions(session)
    assert (action.status, action.error) == ("refused", reason)
    assert fake.writes == []


@db
def test_an_expired_grant_is_refused(session: Session, deps: Deps, now: datetime) -> None:
    acct = account(session)
    msg = message(session, acct, now)
    g = grant(session, acct, now, expires_at=now + timedelta(days=1))
    grant_action(session, g, msg)
    tick(session, deps, now + timedelta(days=2))
    (action,) = actions(session)
    assert action.error == "grant_expired"


@db
@pytest.mark.parametrize(
    ("extracted", "auth", "item", "reason"),
    [
        (False, True, False, "not_extracted"),
        (True, False, False, "sender_not_authenticated"),
        (True, True, True, "email_has_items"),
    ],
)
def test_the_email_conditions_are_rechecked(
    session: Session,
    deps: Deps,
    now: datetime,
    extracted: bool,
    auth: bool,
    item: bool,
    reason: str,
) -> None:
    acct = account(session)
    msg = message(session, acct, now, extracted=extracted, auth=auth)
    if item:
        row = Item(kind="notice", title="Fictional notice", status="dismissed")
        session.add(row)
        session.flush()
        run_id = session.execute(
            sa.select(ExtractionRun.id).where(ExtractionRun.message_id == msg.id)
        ).scalar_one()
        session.add(
            ItemVersion(
                item_id=row.id,
                version=1,
                change_type="create",
                actor="extraction",
                after={"title": "Fictional notice"},
                evidence="A fictional newsletter.",
                message_id=msg.id,
                extraction_run_id=run_id,
            )
        )
        session.commit()
    g = grant(session, acct, now)
    grant_action(session, g, msg)
    tick(session, deps, now)
    (action,) = actions(session)
    assert (action.status, action.error) == ("refused", reason)


@db
def test_the_cap_is_enforced_in_the_recheck(session: Session, deps: Deps, now: datetime) -> None:
    acct = account(session)
    msg = message(session, acct, now)
    g = grant(session, acct, now, cycle_cap=1, kinds=["mark_read", "archive"])
    grant_action(session, g, msg, "mark_read")
    grant_action(session, g, msg, "archive")
    tick(session, deps, now)
    # Both rows share a transaction time here, so which runs first is not
    # fixed; exactly one runs and the other hits the cap
    outcomes = sorted((a.status, a.error) for a in actions(session))
    assert outcomes == [("refused", "cap_reached"), ("succeeded", None)]


# ---- Crashes, retries and read-back ----


@db
def test_a_crashed_label_change_runs_again_once(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    approved(session, msg, now)
    tick(session, deps, now)
    (action,) = actions(session)
    # Simulate a crash after "running" was committed: force the row back
    session.execute(sa.text("ALTER TABLE actions DISABLE TRIGGER USER"))
    session.execute(
        sa.update(Action)
        .where(Action.id == action.id)
        .values(status="running", started_at=now - timedelta(minutes=10))
    )
    session.execute(sa.text("ALTER TABLE actions ENABLE TRIGGER USER"))
    session.commit()
    assert recover(session, now) == 1
    (action,) = actions(session)
    assert (action.status, action.error) == ("pending", "interrupted")


@db
def test_a_crashed_calendar_create_waits_for_the_owner(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    acct = account(session)
    row = Action(
        kind="calendar_create",
        account_id=acct,
        proposal_id=None,
        grant_id=grant(session, acct, now).id,
        target={"calendar_id": "fake-cal", "fields": {"summary": "Lab 14"}},
        idempotency_key=grant_key(acct, uuid.uuid4(), "calendar_create"),
    )
    session.add(row)
    session.commit()
    row.status = "running"
    row.attempts = 1
    row.started_at = now - timedelta(minutes=10)
    session.commit()
    recover(session, now)
    tick(session, deps, now)
    (action,) = actions(session)
    assert (action.status, action.error) == ("needs_confirmation", "interrupted")
    assert fake.writes == []


@db
def test_a_running_action_inside_its_lease_is_left_alone(
    session: Session, deps: Deps, now: datetime
) -> None:
    msg = message(session, account(session), now)
    g = grant(session, msg.account_id, now)
    action = grant_action(session, g, msg)
    action.status = "running"
    action.started_at = now - timedelta(minutes=1)
    session.commit()
    assert recover(session, now) == 0


@db
def test_transient_errors_retry_with_backoff_then_succeed(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    approved(session, msg, now)
    fake.errors = [ActionError("rate_limited", True), ActionError("http_503", True)]
    tick(session, deps, now)
    (action,) = actions(session)
    assert (action.status, action.attempts, action.error) == ("pending", 1, "rate_limited")
    # Not before the backoff
    tick(session, deps, now + timedelta(seconds=30))
    assert actions(session)[0].attempts == 1
    tick(session, deps, now + timedelta(minutes=1))
    assert actions(session)[0].attempts == 2
    tick(session, deps, now + timedelta(minutes=7))
    (action,) = actions(session)
    assert (action.status, action.attempts) == ("succeeded", 3)
    assert fake.writes == [("mark_read", GMAIL_ID)]


@db
def test_three_transient_errors_fail(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    approved(session, msg, now)
    fake.errors = [ActionError("http_503", True) for _ in range(3)]
    for minutes in (0, 1, 7):
        tick(session, deps, now + timedelta(minutes=minutes))
    (action,) = actions(session)
    assert (action.status, action.attempts, action.error) == ("failed", 3, "http_503")


@db
def test_a_permanent_error_fails_at_once(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    proposal = approved(session, msg, now)
    fake.errors = [ActionError("not_found", False)]
    tick(session, deps, now)
    (action,) = actions(session)
    assert (action.status, action.attempts, action.error) == ("failed", 1, "not_found")
    session.refresh(proposal)
    assert proposal.status == "approved"


@db
def test_a_read_back_mismatch_needs_confirmation(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    approved(session, msg, now)
    fake.wrong_read_back = True
    tick(session, deps, now)
    tick(session, deps, now + timedelta(minutes=10))
    (action,) = actions(session)
    assert (action.status, action.error) == ("needs_confirmation", "readback_mismatch")
    assert len(fake.writes) == 1


@db
def test_a_refused_token_fails_without_a_call(
    session: Session, deps: Deps, fake: FakeActions, tokens: FakeTokens, now: datetime
) -> None:
    msg = message(session, account(session), now)
    approved(session, msg, now)
    tokens.refused.add(msg.account_id)
    tick(session, deps, now)
    (action,) = actions(session)
    assert action.status == "failed"
    assert action.error is not None and action.error.startswith("needs_reauth")
    assert fake.writes == []


# ---- Undo ----


@db
def test_undo_is_an_action_of_its_own(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    approved(session, msg, now)
    tick(session, deps, now)
    (original,) = actions(session)
    undo = request_undo(session, original.id)
    again = request_undo(session, original.id)
    assert again.id == undo.id
    assert (undo.kind, undo.undoes_action_id) == ("mark_unread", original.id)
    assert (undo.proposal_id, undo.grant_id) == (None, None)
    assert undo.idempotency_key == undo_key(original.id)
    tick(session, deps, now)
    session.refresh(undo)
    assert undo.status == "succeeded"
    assert "UNREAD" in fake.labels[GMAIL_ID]
    assert fake.writes == [("mark_read", GMAIL_ID), ("mark_unread", GMAIL_ID)]


@db
def test_only_a_succeeded_undoable_action_can_be_undone(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    msg = message(session, account(session), now)
    # A valid one-click email, so the unsubscribe passes its recheck
    (valid,) = [c for c in load_unsubscribe() if c.name == "valid_basic"]
    msg.headers = valid.headers
    msg.from_addr = valid.from_addr
    session.commit()
    approved(session, msg, now, kind="unsubscribe")
    fake_target = {
        "sender": "news@lists.example.org",
        "domain": "lists.example.org",
        "url": "https://lists.example.org/unsub/abc123",
    }
    session.execute(sa.text("ALTER TABLE proposals DISABLE TRIGGER USER"))
    payload = {"account_id": str(msg.account_id), "target": fake_target}
    session.execute(sa.update(Proposal).values(payload=payload, payload_hash=payload_hash(payload)))
    session.execute(sa.text("ALTER TABLE proposals ENABLE TRIGGER USER"))
    session.commit()
    tick(session, deps, now)
    (action,) = actions(session)
    assert action.status == "succeeded"
    assert action.undo_payload is None
    with pytest.raises(NotUndoable):
        request_undo(session, action.id)
    with pytest.raises(NotUndoable):
        request_undo(session, uuid.uuid4())


@db
def test_a_calendar_create_is_undone_by_deleting_that_event(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    acct = account(session, calendar=True)
    msg = message(session, acct, now)
    item = Item(kind="deadline", title="Lab 14", status="open")
    session.add(item)
    session.flush()
    session.add(
        ItemVersion(
            item_id=item.id,
            version=1,
            change_type="create",
            actor="user",
            after={"title": "Lab 14"},
        )
    )
    target = {"calendar_id": CAL, "fields": {"summary": "Lab 14"}}
    payload = {"account_id": str(acct), "target": target}
    session.add(
        Proposal(
            kind="calendar_create",
            item_id=item.id,
            base_version=1,
            payload=payload,
            payload_hash=payload_hash(payload),
            status="approved",
            decided_at=now,
            expires_at=now + timedelta(days=3),
        )
    )
    session.commit()
    del msg
    tick(session, deps, now)
    (created,) = actions(session)
    assert created.status == "succeeded"
    event_id = created.result["event_id"] if created.result else None
    assert event_id in fake.events
    undo = request_undo(session, created.id)
    assert undo.target == {"calendar_id": CAL, "event_id": event_id}
    tick(session, deps, now)
    assert event_id not in fake.events


@db
def test_a_calendar_proposal_on_a_changed_item_is_refused(
    session: Session, deps: Deps, fake: FakeActions, now: datetime
) -> None:
    acct = account(session, calendar=True)
    item = Item(kind="deadline", title="Lab 14", status="open")
    session.add(item)
    session.flush()
    for version in (1, 2):
        session.add(
            ItemVersion(
                item_id=item.id,
                version=version,
                change_type="create" if version == 1 else "status",
                actor="user",
                after={"status": "open"},
            )
        )
    payload = {"account_id": str(acct), "target": {"calendar_id": CAL, "fields": {}}}
    session.add(
        Proposal(
            kind="calendar_create",
            item_id=item.id,
            base_version=1,
            payload=payload,
            payload_hash=payload_hash(payload),
            status="approved",
            decided_at=now,
            expires_at=now + timedelta(days=3),
        )
    )
    session.commit()
    tick(session, deps, now)
    (action,) = actions(session)
    assert (action.status, action.error) == ("refused", "proposal_superseded")
    assert fake.writes == []


# ---- Sealed tokens ----


@db
def test_sealed_tokens_open_only_with_the_private_key(session: Session, now: datetime) -> None:
    acct = account(session)
    private, public = generate_pair()
    blob = Sealer(public).seal("fake-refresh-7", acct, "write")
    session.add(
        Credential(account_id=acct, purpose="write", ciphertext=blob, scopes="x", authorized_at=now)
    )
    session.commit()
    oauth = FakeOAuth("student@example.edu", "http://127.0.0.1:8000/oauth/google/callback")
    token = SealedTokens(session, Opener(private), oauth).access_token(acct, "write")
    assert token.get_secret_value() == "fake-access-refreshed"
    stranger, _ = generate_pair()
    with pytest.raises(ReauthRequiredError):
        SealedTokens(session, Opener(stranger), oauth).access_token(acct, "write")
    session.expire_all()
    row = session.execute(sa.select(Credential)).scalar_one()
    assert (row.needs_reauth, row.last_error) == (True, "open_failed")
    with pytest.raises(ReauthRequiredError):
        SealedTokens(session, Opener(private), oauth).access_token(acct, "write")


@db
def test_a_refused_refresh_flags_the_credential(session: Session, now: datetime) -> None:
    acct = account(session)
    private, public = generate_pair()
    blob = Sealer(public).seal("fake-refresh-9", acct, "calendar")
    session.add(
        Credential(
            account_id=acct, purpose="calendar", ciphertext=blob, scopes="x", authorized_at=now
        )
    )
    session.commit()
    oauth = FakeOAuth("student@example.edu", "http://127.0.0.1:8000/oauth/google/callback")
    oauth.revoked.add("fake-refresh-9")
    with pytest.raises(ReauthRequiredError):
        SealedTokens(session, Opener(private), oauth).access_token(acct, "calendar")
    session.expire_all()
    row = session.execute(sa.select(Credential)).scalar_one()
    assert (row.needs_reauth, row.last_error) == (True, "invalid_grant")


@db
def test_sealed_tokens_never_read_the_read_token(session: Session) -> None:
    private, _ = generate_pair()
    oauth = FakeOAuth("student@example.edu", "http://127.0.0.1:8000/oauth/google/callback")
    with pytest.raises(ValueError):
        SealedTokens(session, Opener(private), oauth).access_token(uuid.uuid4(), "read")


# ---- Entry point ----


def test_the_executor_picks_its_providers() -> None:
    from app.config import ExecutorSettings
    from app.providers.actions import Routed
    from apps.executor.main import providers

    demo = providers(ExecutorSettings(sinan_mode="demo"))
    assert demo is not None
    assert isinstance(demo[0], FakeActions)
    # Live needs the private key and the OAuth client, or stays idle
    assert providers(ExecutorSettings(sinan_mode="live")) is None
    private, _ = generate_pair()
    live = ExecutorSettings(
        sinan_mode="live",
        sinan_executor_private_key=SecretStr(private),
        google_client_id="fake-client-id",
        google_client_secret=SecretStr("fake-client-secret"),
    )
    found = providers(live)
    assert found is not None
    assert isinstance(found[0], Routed)
