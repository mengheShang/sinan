"""Unsubscribe from a notice, end to end (ADR 0021, decisions 8 and 9; Issue #106).

A throwaway Postgres, the real Executor tick, and the real sender pointed
at a local HTTPS server (tests/fake_unsubscribe_server.py). Every address,
domain and URL is fictional.
"""

import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session

from app.actions.executor import Deps, NotUndoable, materialize, request_undo, tick
from app.actions.policy import LEASE
from app.actions.unsubscribe import UnsubscribeError, notice_states, offer, request
from app.db.activity import recent_actions
from app.db.models import Action, Item, ItemVersion, Message, Proposal
from app.providers.actions import Routed
from app.providers.fakes import FakeActions
from app.providers.unsubscribe_send import UnsubscribeSender, is_public
from evals.unsubscribe import load
from tests.fake_unsubscribe_server import FakeEndpoint
from tests.test_digest import MORNING, seed_item
from tests.test_digest import client as client  # noqa: F401  (fixture)
from tests.test_digest import session as session  # noqa: F401  (fixture)

pytestmark = pytest.mark.db

(VALID,) = [c for c in load() if c.name == "valid_basic"]
URL = "https://lists.example.org/unsub/abc123"
SENDER = "news@lists.example.org"
DAYS = 3
LATER = MORNING + timedelta(minutes=1)


class NoTokens:
    """Unsubscribe needs no Google token: asking for one fails the test."""

    def access_token(self, account_id: uuid.UUID, purpose: str) -> SecretStr:
        raise AssertionError("unsubscribe asked for a token")


@pytest.fixture
def endpoint() -> Iterator[FakeEndpoint]:
    server = FakeEndpoint()
    server.start()
    yield server
    server.stop()


def local(host: str, port: int) -> list[str]:
    return ["127.0.0.1"]


def deps_for(endpoint: FakeEndpoint, **values: object) -> Deps:
    """The real sender, reaching the local server only because the test
    allows 127.0.0.1."""
    fields: dict[str, object] = {
        "resolve": local,
        "allowed": lambda _address: True,
        "tls": endpoint.client_tls(),
        "port": endpoint.port,
        "timeout": 2.0,
    }
    fields.update(values)
    sender = UnsubscribeSender(**fields)  # type: ignore[arg-type]
    return Deps(Routed(FakeActions(), other=sender), NoTokens())


def notice(
    session: Session,
    title: str = "Weekly digest",
    headers: dict[str, str] | None = None,
    received: datetime = MORNING,
) -> uuid.UUID:
    """A notice whose email offers a valid one-click unsubscribe."""
    item_id = seed_item(session, title, received)
    item = session.get(Item, item_id)
    assert item is not None
    item.kind = "notice"
    query = sa.select(Message).join(ItemVersion).where(ItemVersion.item_id == item_id)
    msg = session.execute(query).scalar_one()
    msg.headers = dict(VALID.headers if headers is None else headers)
    msg.from_addr = VALID.from_addr
    session.commit()
    return item_id


def confirmed(session: Session, item_id: uuid.UUID) -> Proposal:
    shown = offer(session, item_id)
    proposal = request(session, item_id, shown.payload_hash, MORNING, DAYS)
    session.commit()
    return proposal


def only_action(session: Session) -> Action:
    session.expire_all()
    query = sa.select(Action).where(Action.kind == "unsubscribe")
    (action,) = session.execute(query).scalars()
    return action


# ---- The dialog and the proposal ----


def test_the_offer_shows_sender_domain_and_url(session: Session) -> None:
    found = offer(session, notice(session))
    assert (found.sender, found.domain, found.url) == (SENDER, "lists.example.org", URL)
    assert found.payload["target"] == {"sender": SENDER, "domain": "lists.example.org", "url": URL}
    assert len(found.payload_hash) == 64


def test_what_is_not_offered(session: Session) -> None:
    deadline = seed_item(session, "Lab 14", MORNING, due_at=MORNING + timedelta(days=2))
    unsigned = {k: v for k, v in VALID.headers.items() if k != "DKIM-Signature"}
    bare = notice(session, "Unsigned list", headers=unsigned)
    closed = notice(session, "Old digest")
    item = session.get(Item, closed)
    assert item is not None
    item.status = "dismissed"
    session.commit()
    for item_id, code in [
        (deadline, "not_a_notice"),
        (bare, "not_offered"),
        (closed, "not_open"),
        (uuid.uuid4(), "unknown_item"),
    ]:
        with pytest.raises(UnsubscribeError) as caught:
            offer(session, item_id)
        assert caught.value.code == code


def test_confirming_stores_an_approved_proposal(session: Session) -> None:
    item_id = notice(session)
    with pytest.raises(UnsubscribeError) as caught:
        request(session, item_id, "0" * 64, MORNING, DAYS)
    assert caught.value.code == "changed"
    proposal = confirmed(session, item_id)
    assert proposal.kind == "unsubscribe"
    assert proposal.status == "approved"
    assert proposal.expires_at == MORNING + timedelta(days=3)
    # It names the email, so dismissing the notice does not cancel it
    assert proposal.item_id is None
    assert proposal.message_id is not None


def test_one_request_per_sender(session: Session) -> None:
    confirmed(session, notice(session, "Digest one"))
    second = notice(session, "Digest two")
    shown = offer(session, second)
    with pytest.raises(UnsubscribeError) as caught:
        request(session, second, shown.payload_hash, MORNING, DAYS)
    assert caught.value.code == "already_asked"


# ---- Sending, through the Executor ----


def test_sends_exactly_once(session: Session, endpoint: FakeEndpoint) -> None:
    proposal = confirmed(session, notice(session))
    deps = deps_for(endpoint)
    tick(session, deps, LATER)
    tick(session, deps, LATER + timedelta(minutes=10))
    assert len(endpoint.seen) == 1
    action = only_action(session)
    assert action.status == "succeeded"
    assert action.result == {"status": 200}
    session.refresh(proposal)
    assert proposal.status == "executed"


def test_a_redirect_needs_confirmation_and_is_not_resent(
    session: Session, endpoint: FakeEndpoint
) -> None:
    endpoint.behaviour.status = 302
    endpoint.behaviour.headers = {"Location": "https://lists.example.org/confirm"}
    confirmed(session, notice(session))
    deps = deps_for(endpoint)
    tick(session, deps, LATER)
    tick(session, deps, LATER + timedelta(minutes=10))
    action = only_action(session)
    assert (action.status, action.error) == ("needs_confirmation", "redirected")
    assert len(endpoint.seen) == 1


def test_a_private_address_through_dns_is_refused(session: Session, endpoint: FakeEndpoint) -> None:
    confirmed(session, notice(session))
    tick(session, deps_for(endpoint, allowed=is_public), LATER)
    action = only_action(session)
    assert (action.status, action.error) == ("failed", "private_address")
    assert endpoint.seen == []


def test_nothing_sent_may_be_retried(session: Session, endpoint: FakeEndpoint) -> None:
    confirmed(session, notice(session))
    tick(session, deps_for(endpoint, port=1), LATER)
    action = only_action(session)
    assert (action.status, action.error, action.attempts) == ("pending", "connect_error", 1)
    tick(session, deps_for(endpoint), LATER + timedelta(minutes=2))
    assert only_action(session).status == "succeeded"
    assert len(endpoint.seen) == 1


def test_no_resend_after_a_crash(session: Session, endpoint: FakeEndpoint) -> None:
    confirmed(session, notice(session))
    materialize(session)
    action = only_action(session)
    # A crash after the row said "running", before the outcome was written
    action.status = "running"
    action.attempts = 1
    action.started_at = LATER
    session.commit()
    deps = deps_for(endpoint)
    tick(session, deps, LATER + LEASE + timedelta(seconds=1))
    tick(session, deps, LATER + LEASE + timedelta(minutes=10))
    action = only_action(session)
    assert (action.status, action.error) == ("needs_confirmation", "interrupted")
    assert endpoint.seen == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"List-Unsubscribe-Post": None}, "invalid_no_one_click"),
        ({"List-Unsubscribe": "<https://lists.example.org/unsub/other>"}, "payload_mismatch"),
    ],
)
def test_the_executor_checks_the_email_again(
    session: Session, endpoint: FakeEndpoint, change: dict[str, str | None], error: str
) -> None:
    item_id = notice(session)
    confirmed(session, item_id)
    query = sa.select(Message).join(ItemVersion).where(ItemVersion.item_id == item_id)
    msg = session.execute(query).scalar_one()
    headers = {**msg.headers, **change}
    msg.headers = {k: v for k, v in headers.items() if v is not None}
    session.commit()
    tick(session, deps_for(endpoint), LATER)
    action = only_action(session)
    assert (action.status, action.error) == ("refused", error)
    assert endpoint.seen == []


def test_an_expired_approval_is_not_sent(session: Session, endpoint: FakeEndpoint) -> None:
    confirmed(session, notice(session))
    tick(session, deps_for(endpoint), MORNING + timedelta(days=3, minutes=1))
    action = only_action(session)
    assert (action.status, action.error) == ("refused", "proposal_expired")
    assert endpoint.seen == []


def test_there_is_no_undo(session: Session, endpoint: FakeEndpoint) -> None:
    confirmed(session, notice(session))
    tick(session, deps_for(endpoint), LATER)
    action = only_action(session)
    with pytest.raises(NotUndoable):
        request_undo(session, action.id)
    (shown,) = recent_actions(session, LATER)
    assert (shown.kind, shown.can_undo) == ("unsubscribe", False)


# ---- The home page ----


def test_notice_states(session: Session, endpoint: FakeEndpoint) -> None:
    first = notice(session, "Digest one")
    assert notice_states(session, [first])[first].unsubscribe == "offer"
    confirmed(session, first)
    assert notice_states(session, [first])[first].unsubscribe == "requested"
    tick(session, deps_for(endpoint), LATER)
    later = notice(session, "Digest two", received=LATER + timedelta(hours=1))
    states = notice_states(session, [first, later])
    assert states[first].unsubscribe == "unsubscribed"
    assert states[first].still_mailing is False
    # Marked at once, with no grace period (owner, 2026-12-01)
    assert states[later].still_mailing is True


def test_a_failed_attempt_can_be_asked_again(session: Session, endpoint: FakeEndpoint) -> None:
    endpoint.behaviour.status = 404
    item_id = notice(session)
    confirmed(session, item_id)
    tick(session, deps_for(endpoint), LATER)
    assert notice_states(session, [item_id])[item_id].unsubscribe == "offer"


# ---- API ----


def test_the_api(client: TestClient, session: Session) -> None:
    item_id = notice(session)
    shown = client.get(f"/items/{item_id}/unsubscribe").json()
    assert shown["sender"] == SENDER
    assert shown["domain"] == "lists.example.org"
    assert shown["url"] == URL
    assert shown["expires_in_days"] == 3
    home = client.get("/home").json()
    (group,) = home["notice_groups"]
    (line,) = group["notices"]
    assert (line["unsubscribe"], line["still_mailing"]) == ("offer", False)
    wrong = client.post(f"/items/{item_id}/unsubscribe", json={"payload_hash": "0" * 64})
    assert wrong.status_code == 409
    body = {"payload_hash": shown["payload_hash"]}
    assert client.post(f"/items/{item_id}/unsubscribe", json=body).status_code == 201
    assert client.post(f"/items/{item_id}/unsubscribe", json=body).status_code == 409
    (line,) = client.get("/home").json()["notice_groups"][0]["notices"]
    assert line["unsubscribe"] == "requested"


def test_the_api_refuses_what_is_not_offered(client: TestClient, session: Session) -> None:
    deadline = seed_item(session, "Lab 14", MORNING, due_at=MORNING + timedelta(days=2))
    assert client.get(f"/items/{deadline}/unsubscribe").status_code == 409
    assert client.get(f"/items/{uuid.uuid4()}/unsubscribe").status_code == 404
