"""The demo on any start date: recent mail, deadlines still ahead, and the
account connected without a click (Issue #151). Everything is fictional."""

import json
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.config import Settings
from app.crypto import TokenCipher, generate_key
from app.db.accounts import list_accounts, refresh_read_token
from app.db.extract import extract_pending
from app.db.models import Account, Item, Proposal
from app.db.sync import FIRST_WINDOW, sync_account
from app.extraction.deadlines import parse_due
from app.extraction.prefilter import EXAMPLE_RULES, load_rules
from app.oauth import PendingFlows
from app.providers import factory
from app.providers.demo_data import DEMO_EMAIL, DEMO_ZONE, DemoMailbox, demo_mailbox
from app.providers.fakes import FakeExtractor, FakeMailReader, FakeOAuth
from app.providers.mail import MailMessage

# The real function: tests/conftest.py replaces the module's for every test
from apps.api.demo import connect_demo, prepare_demo
from apps.api.oauth import Connector

REDIRECT = "http://127.0.0.1:8000/oauth/google/callback"
FIRST_DAY = datetime(2026, 12, 16, 8, 30, tzinfo=UTC)
# A year of start days covers month and year ends, a leap-free February and
# both daylight-saving changes
YEAR = [FIRST_DAY + timedelta(days=n) for n in range(366)]
# Late evening in California, when it is already the next day in UTC
NEW_YEAR_EVE = datetime(2027, 1, 1, 7, 30, tzinfo=UTC)


def replies(box: DemoMailbox) -> list[tuple[MailMessage, dict[str, str]]]:
    """Each email with the items the fake model reports for it."""
    fake = FakeExtractor(box.responses)
    found: list[tuple[MailMessage, dict[str, str]]] = []
    for msg in box.messages:
        reply = json.loads(fake.extract("p", msg.body_text or ""))
        found.extend((msg, item) for item in reply["items"])
    return found


def test_every_start_day_gives_recent_mail_and_future_deadlines() -> None:
    for now in [*YEAR, NEW_YEAR_EVE]:
        box = demo_mailbox(now)
        for msg in box.messages:
            assert now - FIRST_WINDOW < msg.received_at < now
        found = replies(box)
        assert len(found) == len(box.responses)
        for msg, item in found:
            assert item["evidence"] in (msg.body_text or "")
            assert item["due_raw"] in item["evidence"]
            assert msg.sent_at is not None
            due = parse_due(item["due_raw"], msg.sent_at, DEMO_ZONE)
            assert due.due_at is not None, (now, item["due_raw"], due.reason)
            assert now + timedelta(days=2) < due.due_at < now + timedelta(days=15)


def test_the_reader_and_the_extractor_share_one_mailbox() -> None:
    assert factory.demo_box() is factory.demo_box()


def make_session(conn: Connection) -> Session:
    return Session(bind=conn, join_transaction_mode="create_savepoint")


def connector(now: datetime) -> Connector:
    fake = FakeOAuth(DEMO_EMAIL, REDIRECT)
    cipher = TokenCipher(generate_key())
    return Connector(fake, cipher, PendingFlows(), "http://127.0.0.1:3000", lambda: now)


@pytest.mark.db
@pytest.mark.parametrize("now", [FIRST_DAY, NEW_YEAR_EVE])
def test_a_fresh_demo_has_items(conn: Connection, now: datetime) -> None:
    session = make_session(conn)
    connect_demo(session, connector(now))
    (account,) = list_accounts(session)
    box = demo_mailbox(now)
    reader = FakeMailReader(DEMO_EMAIL, box.messages)
    result = sync_account(session, reader, account.id, now)
    assert result.stored == len(box.messages)
    rules = load_rules(EXAMPLE_RULES)
    extract_pending(session, FakeExtractor(box.responses), rules, cap=100)
    items = session.execute(sa.select(Item).order_by(Item.title)).scalars()
    assert [(i.title, i.status) for i in items] == [
        ("Homework 3", "open"),
        ("Resume workshop registration", "open"),
        ("Sign up for a project group", "open"),
    ]
    proposal = session.execute(sa.select(Proposal)).scalar_one()
    assert proposal.status == "pending"


@pytest.mark.db
def test_a_restart_renews_the_token_and_keeps_the_role(conn: Connection) -> None:
    session = make_session(conn)
    connect_demo(session, connector(FIRST_DAY))
    session.execute(sa.update(Account).values(role="personal"))
    session.commit()
    # A new process has a new key and, here, runs after the token's 7 days
    later = connector(FIRST_DAY + timedelta(days=8))
    connect_demo(session, later)
    (account,) = list_accounts(session)
    assert account.role == "personal"
    assert account.authorized_at == FIRST_DAY + timedelta(days=8)
    token = refresh_read_token(session, later.cipher, later.client, account.id)
    assert token is not None


def test_live_mode_never_connects_the_demo_account(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> None:
        raise AssertionError("live mode must not reach the database here")

    monkeypatch.setattr("apps.api.demo.get_engine", refuse)
    monkeypatch.setattr("apps.api.demo.get_connector", refuse)
    prepare_demo(Settings.model_construct(sinan_mode="live"))
