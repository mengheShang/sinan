"""A notice's read state in step with Gmail (ADR 0021, decision 6; Issue #101).

Fictional mail, FakeMailReader for sync and the API test client. Every
address, ID and title is fictional.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.models import (
    Account,
    AuditEvent,
    Credential,
    ExtractionRun,
    Item,
    ItemVersion,
    Message,
    Proposal,
)
from app.db.read_sync import READ_REASON, apply_gmail_read, request_mark_read
from app.db.sync import sync_account
from app.extraction.prompt import PROMPT_HASH, PROMPT_VERSION
from app.proposals import payload_hash
from app.providers.fakes import FakeMailReader
from app.providers.gmail import track_read
from app.providers.mail import MailMessage
from tests.test_digest import MORNING
from tests.test_digest import client as client  # noqa: F401  (fixture)
from tests.test_digest import session as session  # noqa: F401  (fixture)

EMAIL = "student@example.edu"


# ---- Reading Gmail's history (pure) ----


def change(msg_id: str, labels: list[str]) -> dict[str, object]:
    return {"message": {"id": msg_id}, "labelIds": labels}


def test_losing_unread_means_read() -> None:
    read: dict[str, None] = {}
    track_read({"labelsRemoved": [change("a", ["UNREAD"]), change("b", ["INBOX"])]}, read)
    assert list(read) == ["a"]


def test_getting_unread_back_cancels_it() -> None:
    read: dict[str, None] = {}
    track_read({"labelsRemoved": [change("a", ["UNREAD"])]}, read)
    track_read({"labelsAdded": [change("a", ["UNREAD"])]}, read)
    assert read == {}


# ---- Database ----

db = pytest.mark.db


def account(session: Session, write: bool = True) -> uuid.UUID:
    row = Account(provider="gmail", email=EMAIL, role="personal")
    session.add(row)
    session.flush()
    if write:
        session.add(
            Credential(
                account_id=row.id,
                purpose="write",
                ciphertext=b"\x02sealed-fake-bytes",
                scopes="https://www.googleapis.com/auth/gmail.modify",
                authorized_at=MORNING,
            )
        )
    session.commit()
    return row.id


def message(
    session: Session, account_id: uuid.UUID, gmail_id: str, labels: list[str] | None = None
) -> Message:
    msg = Message(
        account_id=account_id,
        provider_msg_id=gmail_id,
        received_at=MORNING - timedelta(hours=2),
        sent_at=MORNING - timedelta(hours=2),
        from_addr="events@example.edu",
        subject="Fictional events this week",
        headers={},
        label_ids=labels if labels is not None else ["INBOX", "UNREAD"],
        body_text="A fictional list of events.",
    )
    session.add(msg)
    session.flush()
    return msg


def item(session: Session, msg: Message, kind: str = "notice", title: str = "Talk") -> uuid.UUID:
    run = session.execute(
        sa.select(ExtractionRun).where(ExtractionRun.message_id == msg.id)
    ).scalar_one_or_none()
    if run is None:
        run = ExtractionRun(
            message_id=msg.id,
            prompt_version=PROMPT_VERSION,
            prompt_hash=PROMPT_HASH,
            model="fake-extractor",
            status="ok",
        )
        session.add(run)
        session.flush()
    row = Item(kind=kind, title=title, status="open")
    session.add(row)
    session.flush()
    session.add(
        ItemVersion(
            item_id=row.id,
            version=1,
            change_type="create",
            actor="extraction",
            after={"kind": kind, "title": title},
            evidence="A fictional list of events.",
            message_id=msg.id,
            extraction_run_id=run.id,
        )
    )
    session.commit()
    return row.id


def proposals(session: Session) -> list[Proposal]:
    return list(session.execute(sa.select(Proposal)).scalars())


def dismiss(session: Session, item_id: uuid.UUID) -> None:
    session.execute(sa.update(Item).where(Item.id == item_id).values(status="dismissed"))
    session.commit()


# ---- Dashboard to Gmail ----


@db
def test_dismissing_a_notice_asks_to_mark_its_email_read(session: Session) -> None:
    acct = account(session)
    msg = message(session, acct, "fake001")
    notice = item(session, msg)
    dismiss(session, notice)
    made = request_mark_read(session, [notice], MORNING)
    session.commit()
    (proposal,) = proposals(session)
    assert made == [proposal.id]
    assert (proposal.kind, proposal.status, proposal.message_id) == (
        "mark_read",
        "approved",
        msg.id,
    )
    assert proposal.decided_at == MORNING
    assert proposal.payload == {"account_id": str(acct), "target": {"gmail_id": "fake001"}}
    assert proposal.payload_hash == payload_hash(proposal.payload)
    assert proposal.expires_at == MORNING + timedelta(days=7)
    event = session.execute(
        sa.select(AuditEvent).where(AuditEvent.event_type == "proposal.created")
    ).scalar_one()
    assert (event.actor, event.data["item_id"]) == ("user", str(notice))


@db
def test_asking_twice_makes_one_proposal(session: Session) -> None:
    msg = message(session, account(session), "fake001")
    first = item(session, msg, title="Talk")
    second = item(session, msg, title="Concert")
    dismiss(session, first)
    dismiss(session, second)
    request_mark_read(session, [first, second], MORNING)
    request_mark_read(session, [first], MORNING)
    session.commit()
    assert len(proposals(session)) == 1


@db
@pytest.mark.parametrize(
    "setup",
    ["already_read", "open_todo", "open_deadline", "actions_off", "not_dismissed", "a_todo"],
)
def test_the_skip_rules(session: Session, setup: str) -> None:
    acct = account(session, write=setup != "actions_off")
    labels = ["INBOX"] if setup == "already_read" else None
    msg = message(session, acct, "fake001", labels)
    kind = "todo" if setup == "a_todo" else "notice"
    target = item(session, msg, kind=kind)
    if setup in ("open_todo", "open_deadline"):
        item(session, msg, kind=setup.removeprefix("open_"), title="Sign up")
    if setup != "not_dismissed":
        dismiss(session, target)
    assert request_mark_read(session, [target], MORNING) == []
    assert proposals(session) == []


@db
def test_a_closed_todo_from_the_same_email_does_not_block(session: Session) -> None:
    msg = message(session, account(session), "fake001")
    notice = item(session, msg)
    todo = item(session, msg, kind="todo", title="Sign up")
    dismiss(session, todo)
    dismiss(session, notice)
    assert len(request_mark_read(session, [notice], MORNING)) == 1


@db
def test_a_flagged_write_token_counts_as_actions_off(session: Session) -> None:
    acct = account(session)
    session.execute(sa.update(Credential).values(needs_reauth=True))
    msg = message(session, acct, "fake001")
    notice = item(session, msg)
    dismiss(session, notice)
    assert request_mark_read(session, [notice], MORNING) == []


@db
def test_the_api_dismiss_asks_once(client: TestClient, session: Session) -> None:
    msg = message(session, account(session), "fake001")
    notice = item(session, msg)
    resp = client.post(f"/items/{notice}/status", json={"status": "dismissed"})
    assert resp.status_code == 200
    again = client.post(f"/items/{notice}/status", json={"status": "dismissed"})
    assert again.status_code == 409
    (proposal,) = proposals(session)
    assert proposal.status == "approved"


@db
def test_reopen_and_dismiss_again_does_not_ask_again(client: TestClient, session: Session) -> None:
    msg = message(session, account(session), "fake001")
    notice = item(session, msg)
    for status in ("dismissed", "open", "dismissed"):
        assert client.post(f"/items/{notice}/status", json={"status": status}).status_code == 200
    assert len(proposals(session)) == 1


@db
def test_the_api_dismiss_all_asks_for_each_email(client: TestClient, session: Session) -> None:
    acct = account(session)
    notices = [item(session, message(session, acct, f"fake00{n}")) for n in range(3)]
    resp = client.post("/notices/dismiss", json={"ids": [str(i) for i in notices]})
    assert resp.json() == {"dismissed": 3}
    assert len(proposals(session)) == 3


@db
def test_dismissing_a_todo_asks_nothing(client: TestClient, session: Session) -> None:
    msg = message(session, account(session), "fake001")
    todo = item(session, msg, kind="todo")
    client.post(f"/items/{todo}/status", json={"status": "dismissed"})
    assert proposals(session) == []


# ---- Gmail to Dashboard ----


@db
def test_read_in_gmail_dismisses_the_notice(session: Session) -> None:
    acct = account(session)
    msg = message(session, acct, "fake001")
    notice = item(session, msg)
    assert apply_gmail_read(session, acct, ["fake001"]) == 1
    session.commit()
    session.refresh(msg)
    assert "UNREAD" not in msg.label_ids
    assert session.get_one(Item, notice).status == "dismissed"
    last = session.execute(
        sa.select(ItemVersion)
        .where(ItemVersion.item_id == notice)
        .order_by(ItemVersion.version.desc())
        .limit(1)
    ).scalar_one()
    assert (last.change_type, last.actor) == ("status", "system")
    assert last.after == {"status": "dismissed", "reason": READ_REASON}
    assert last.message_id == msg.id
    # Gmail already has it read, so nothing is sent back
    assert proposals(session) == []


@db
@pytest.mark.parametrize("kind", ["todo", "deadline"])
def test_read_in_gmail_never_changes_work(session: Session, kind: str) -> None:
    acct = account(session)
    msg = message(session, acct, "fake001")
    work = item(session, msg, kind=kind)
    assert apply_gmail_read(session, acct, ["fake001"]) == 0
    session.commit()
    assert session.get_one(Item, work).status == "open"


@db
def test_read_in_gmail_only_touches_that_account(session: Session) -> None:
    acct = account(session)
    other = Account(provider="gmail", email="other@example.edu", role="school")
    session.add(other)
    session.flush()
    notice = item(session, message(session, other.id, "fake001"))
    assert apply_gmail_read(session, acct, ["fake001"]) == 0
    assert session.get_one(Item, notice).status == "open"


def mail(n: int) -> MailMessage:
    when = datetime(2026, 11, 10, 9, 0, tzinfo=UTC) + timedelta(minutes=n)
    return MailMessage(
        provider_msg_id=f"m{n:03d}",
        thread_id=None,
        received_at=when,
        sent_at=when,
        from_addr="events@example.edu",
        subject=f"Fictional notice {n}",
        body_text="Synthetic body.",
        label_ids=["INBOX", "UNREAD"],
    )


@db
def test_sync_dismisses_notices_read_in_gmail(session: Session) -> None:
    acct = account(session)
    reader = FakeMailReader(EMAIL, [mail(1), mail(2)])
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    sync_account(session, reader, acct, now)
    stored = {m.provider_msg_id: m for m in session.execute(sa.select(Message)).scalars()}
    notice = item(session, stored["m001"])
    todo = item(session, stored["m002"], kind="todo")
    reader.read_in_gmail("m001")
    reader.read_in_gmail("m002")
    sync_account(session, reader, acct, now + timedelta(minutes=15))
    assert session.get_one(Item, notice).status == "dismissed"
    assert session.get_one(Item, todo).status == "open"
    # Both syncs share one transaction time here, so their audit events cannot
    # be told apart by time: check the pair of counts instead
    events = session.execute(sa.select(AuditEvent).where(AuditEvent.event_type == "sync")).scalars()
    counts = sorted((e.data["read"], e.data["read_dismissed"]) for e in events)
    assert counts == [(0, 0), (2, 1)]
