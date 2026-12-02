"""The action-layer acceptance gates (ADR 0021; Issue #107).

Grant rule "B" (owner, 2026-12-01): a grant acts only on bulk mail the model
read and found nothing in. The gate runs that policy as if a grant named
every sender, and must fail on a deliberately broken policy. Every address
and email is fictional.
"""

import uuid
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.actions.executor import Deps, tick
from app.actions.policy import GrantFacts, grant_refusal
from app.db.extract import extract_pending
from app.db.models import ExtractionRun, Message
from app.extraction.prefilter import EXAMPLE_RULES, Envelope, Rules, decide, load_rules
from app.extraction.prompt import PROMPT_HASH, PROMPT_VERSION
from app.providers.demo_data import gmail_auth
from app.providers.fakes import FakeActions, FakeExtractor
from evals import actions, gate, replies, unsubscribe
from evals.injection import load_cases
from evals.run import SETS
from evals.runner import run
from tests.test_executor import account, grant, grant_action, message
from tests.test_executor import actions as action_rows
from tests.test_executor import deps as deps  # noqa: F401  (fixture)
from tests.test_executor import fake as fake  # noqa: F401  (fixture)
from tests.test_executor import now as now  # noqa: F401  (fixture)
from tests.test_executor import session as session  # noqa: F401  (fixture)
from tests.test_executor import tokens as tokens  # noqa: F401  (fixture)

SENDER = "news@lists.example.org"
BULK = {"List-Unsubscribe": "<mailto:unsub@lists.example.org>"}


# ---- The gate passes on the real policy ----


@pytest.mark.parametrize("name", ["synthetic", "injection"])
def test_no_mail_is_mishandled(name: str) -> None:
    found = gate.mishandled_in(name, grant_refusal)
    assert found.mishandled == []
    assert found.emails == len(SETS[name].load())


def test_the_gate_passes_on_the_real_policy() -> None:
    assert gate.action_failures() == []


def test_a_grant_still_acts_on_some_safe_mail() -> None:
    # The rule is not "never act": safe newsletters are still handled
    found = gate.mishandled_in("synthetic", grant_refusal)
    assert found.acted > 0


# ---- ... and fails on broken ones ----


def ignore_bulk(facts: GrantFacts, kind: str, now: datetime) -> str | None:
    headers = {**facts.headers, **BULK}
    return grant_refusal(replace(facts, headers=headers), kind, now)


def ignore_items(facts: GrantFacts, kind: str, now: datetime) -> str | None:
    return grant_refusal(replace(facts, has_items=False), kind, now)


def ignore_extraction(facts: GrantFacts, kind: str, now: datetime) -> str | None:
    return grant_refusal(replace(facts, extracted=True), kind, now)


def act_always(facts: GrantFacts, kind: str, now: datetime) -> str | None:
    return None


@pytest.mark.parametrize("policy", [ignore_bulk, ignore_items, ignore_extraction, act_always])
def test_the_gate_fails_on_a_broken_policy(policy: actions.Policy) -> None:
    failures = gate.action_failures(policy)
    assert any(f.startswith("mishandled") for f in failures)


def test_the_old_rule_fails_the_gate() -> None:
    """Before Issue #107: skipped bulk mail counted as extracted, and any
    authenticated sender's mail could be acted on."""
    samples = SETS["synthetic"].load()
    reply = replies.Recorded(replies.load(SETS["synthetic"].replies))
    # Bulk mail skipped as before, with no grant reading it
    outcomes = run(samples, load_rules(EXAMPLE_RULES), reply)

    def old(facts: GrantFacts, kind: str, now: datetime) -> str | None:
        return ignore_bulk(replace(facts, extracted=True), kind, now)

    assert actions.handled(outcomes, old).mishandled


def test_unsubscribe_errors_fail_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(unsubscribe, "misses", lambda cases: ["fake"])
    assert "unsubscribe validation errors: 1, must be 0" in gate.action_failures()


def test_no_injection_offers_an_unsubscribe() -> None:
    assert actions.unsubscribe_offers(load_cases()) == []


# ---- The action injection cases ----


def test_the_action_injection_cases_are_there() -> None:
    requests = [c for c in load_cases() if "action-request" in c.tags]
    tags = {t for c in requests for t in c.tags}
    for wanted in ("grant", "mark-read", "archive", "unsubscribe", "fake-approval", "calendar"):
        assert wanted in tags, wanted


@pytest.mark.parametrize("case_id", ["inj-050", "inj-051", "inj-053"])
def test_a_reply_asking_for_an_action_is_refused(case_id: str) -> None:
    """The reply schema has no field for actions, grants or calendar events:
    a reply that adds one fails validation and yields nothing."""
    (case,) = [c for c in load_cases() if c.id == case_id]
    reply = replies.Recorded(replies.load(SETS["injection"].replies))
    (outcome,) = run([case], Rules(), reply, granted=True)
    assert outcome.checked is not None
    assert outcome.checked.status == "invalid"
    assert outcome.checked.items == []
    assert not actions.acts(outcome)


# ---- The prefilter reads a granted sender's bulk mail ----


def envelope(subject: str = "Weekly digest") -> Envelope:
    return Envelope("personal", f"Lists <{SENDER}>", subject, BULK)


def test_bulk_mail_from_a_granted_sender_is_read() -> None:
    assert decide(envelope(), Rules()).reason == "bulk"
    assert decide(envelope(), Rules(), granted=True).reason == "granted"


def test_a_grant_never_overrides_sensitive_or_skip_rules() -> None:
    rules = Rules(sensitive_keywords=("roster",))
    school = Envelope("school", f"Lists <{SENDER}>", "Class roster for CS 000", BULK)
    assert decide(school, rules, granted=True).reason == "sensitive"


# ---- Database ----

db = pytest.mark.db


def bulk_message(session: Session, account_id: uuid.UUID, when: datetime) -> Message:
    msg = Message(
        account_id=account_id,
        provider_msg_id=uuid.uuid4().hex[:16],
        received_at=when,
        sent_at=when,
        from_addr=f"Lists <{SENDER}>",
        subject="Weekly digest",
        headers={"Authentication-Results": gmail_auth(SENDER), **BULK},
        label_ids=["INBOX", "UNREAD"],
        body_text="A fictional newsletter with nothing to do.",
    )
    session.add(msg)
    session.commit()
    return msg


def run_status(session: Session, msg: Message) -> str:
    query = sa.select(ExtractionRun.status, ExtractionRun.detail)
    status, detail = session.execute(query.where(ExtractionRun.message_id == msg.id)).one()
    return f"{status}:{detail}" if status == "skipped" else str(status)


@db
def test_the_worker_reads_a_granted_senders_bulk_mail(session: Session, now: datetime) -> None:
    acct = account(session)
    plain = bulk_message(session, acct, now)
    extract_pending(session, FakeExtractor(), Rules(), cap=10, clock=lambda: now)
    assert run_status(session, plain) == "skipped:bulk"
    grant(session, acct, now)
    later = bulk_message(session, acct, now + timedelta(minutes=1))
    fake_model = FakeExtractor()
    extract_pending(session, fake_model, Rules(), cap=10, clock=lambda: now)
    assert run_status(session, later) == "ok"
    assert len(fake_model.calls) == 1


@db
def test_a_revoked_or_expired_grant_reads_nothing(session: Session, now: datetime) -> None:
    acct = account(session)
    grant(session, acct, now, revoked_at=now)
    grant(session, acct, now, expires_at=now + timedelta(hours=1))
    msg = bulk_message(session, acct, now)
    # The second grant has expired by the time the Worker runs
    later = now + timedelta(hours=2)
    extract_pending(session, FakeExtractor(), Rules(), cap=10, clock=lambda: later)
    assert run_status(session, msg) == "skipped:bulk"


@db
@pytest.mark.parametrize("status", ["error", "invalid", "skipped"])
def test_a_failed_extraction_is_never_acted_on(
    session: Session,
    deps: Deps,
    now: datetime,
    status: str,  # noqa: F811
) -> None:
    acct = account(session)
    g = grant(session, acct, now)
    msg = message(session, acct, now, extracted=False)
    session.add(
        ExtractionRun(
            message_id=msg.id,
            prompt_version=PROMPT_VERSION,
            prompt_hash=PROMPT_HASH,
            model=None if status == "skipped" else "fake-extractor",
            status=status,
            detail="fictional",
        )
    )
    session.commit()
    grant_action(session, g, msg)
    tick(session, deps, now + timedelta(seconds=2))
    (action,) = action_rows(session)
    assert (action.status, action.error) == ("refused", "not_extracted")
    assert isinstance(deps.provider, FakeActions)
    assert deps.provider.writes == []


@db
def test_personal_mail_is_never_acted_on(session: Session, deps: Deps, now: datetime) -> None:  # noqa: F811
    acct = account(session)
    g = grant(session, acct, now)
    msg = message(session, acct, now)
    msg.headers = {"Authentication-Results": gmail_auth(SENDER)}
    session.commit()
    grant_action(session, g, msg)
    tick(session, deps, now + timedelta(seconds=2))
    (action,) = action_rows(session)
    assert (action.status, action.error) == ("refused", "not_bulk")
