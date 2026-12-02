"""Standing grants (ADR 0021, decision 5, amended 2026-12-01; Issue #102).

Fictional mail and addresses only. Grants get the real transaction time as
`created_at` (migration 0009), so these tests use the real clock.
"""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.actions.executor import Deps, tick
from app.actions.grant_queue import enqueue
from app.actions.grants import GrantError, GrantRequest, checked, clean_senders, create, revoke
from app.actions.policy import GrantFacts, grant_refusal
from app.auth import Auth, LoginLimiter, SessionSigner, hash_password
from app.db.models import (
    Account,
    Action,
    AuditEvent,
    ExtractionRun,
    Grant,
    Item,
    ItemVersion,
    Message,
)
from app.extraction.prompt import PROMPT_HASH, PROMPT_VERSION
from app.providers.demo_data import gmail_auth
from app.providers.fakes import FakeActions, FakeTokens
from apps.api.auth import COOKIE, get_auth
from apps.api.clock import get_clock
from apps.api.main import app
from apps.api.oauth import get_session
from tests.test_digest import session as session  # noqa: F401  (fixture)

SENDER = "news@lists.example.org"
BULK = {"List-Unsubscribe": "<mailto:unsub@lists.example.org>"}
REPO = Path(__file__).resolve().parent.parent
SECRET = "fake-session-secret-for-tests-only-0123456789"


# ---- Owner requests (pure) ----


def test_senders_are_exact_lowercase_addresses() -> None:
    assert clean_senders([" News@Lists.Example.org ", "news@lists.example.org"]) == [SENDER]


@pytest.mark.parametrize(
    "bad",
    [["lists.example.org"], ["@lists.example.org"], ["*@lists.example.org"], ["a b@x.org"], []],
)
def test_domains_and_wildcards_are_refused(bad: list[str]) -> None:
    with pytest.raises(GrantError):
        clean_senders(bad)


def request(**values: object) -> GrantRequest:
    fields: dict[str, object] = {
        "account_id": uuid.uuid4(),
        "senders": [SENDER],
        "kinds": ["mark_read"],
        "days": 30,
    }
    fields.update(values)
    return GrantRequest(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("values", "code"),
    [
        ({"kinds": []}, "bad_kinds"),
        ({"kinds": ["send"]}, "bad_kinds"),
        ({"kinds": ["label"]}, "bad_label"),
        ({"kinds": ["label"], "label": "Newsletters"}, "bad_label"),
        ({"kinds": ["label"], "label": "Sinan/"}, "bad_label"),
        ({"label": "Sinan/News"}, "label_without_kind"),
        ({"days": 0}, "bad_days"),
        ({"days": 91}, "bad_days"),
        ({"cycle_cap": 21}, "bad_cap"),
    ],
)
def test_bad_requests(values: dict[str, object], code: str) -> None:
    with pytest.raises(GrantError) as caught:
        checked(request(**values))
    assert caught.value.code == code


def test_a_good_label_request() -> None:
    assert checked(request(kinds=["label", "archive"], label="Sinan/News")) == (
        [SENDER],
        ["archive", "label"],
        "Sinan/News",
    )


# ---- The policy's new conditions (pure) ----


def facts(**values: object) -> GrantFacts:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    fields: dict[str, object] = {
        "revoked": False,
        "paused": False,
        "expires_at": now + timedelta(days=30),
        "kinds": frozenset({"mark_read", "label"}),
        "senders": frozenset({SENDER}),
        "cap": 20,
        "used": 0,
        "from_addr": f"News <{SENDER}>",
        "headers": {"Authentication-Results": gmail_auth(SENDER), **BULK},
        "extracted": True,
        "has_items": False,
        "received_at": now - timedelta(hours=1),
        "created_at": now - timedelta(days=1),
        "label": "Sinan/News",
        "target_label": "Sinan/News",
    }
    fields.update(values)
    return GrantFacts(**fields)  # type: ignore[arg-type]


NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def test_a_matching_email_passes() -> None:
    assert grant_refusal(facts(), "mark_read", NOW) is None
    assert grant_refusal(facts(), "label_add", NOW) is None


@pytest.mark.parametrize(
    ("values", "kind", "reason"),
    [
        ({"received_at": NOW - timedelta(days=2)}, "mark_read", "before_grant"),
        ({"received_at": None}, "mark_read", "before_grant"),
        ({"target_label": "Sinan/Other"}, "label_add", "label_not_granted"),
        ({"senders": frozenset({"other@lists.example.org"})}, "mark_read", "sender_not_granted"),
        ({"headers": BULK}, "mark_read", "sender_not_authenticated"),
        # Issue #107: personal mail, with no bulk header, is never acted on
        (
            {"headers": {"Authentication-Results": gmail_auth(SENDER)}},
            "mark_read",
            "not_bulk",
        ),
        (
            {"headers": {"Authentication-Results": gmail_auth(SENDER), "Precedence": "bulk"}},
            "mark_read",
            None,
        ),
        ({"has_items": True}, "mark_read", "email_has_items"),
        ({"extracted": False}, "mark_read", "not_extracted"),
        ({"kinds": frozenset({"label"})}, "mark_read", "kind_not_granted"),
    ],
)
def test_each_condition_refuses_on_its_own(
    values: dict[str, object], kind: str, reason: str | None
) -> None:
    assert grant_refusal(facts(**values), kind, NOW) == reason


# ---- Database ----

db = pytest.mark.db


def now() -> datetime:
    return datetime.now(UTC)


def account(session: Session) -> uuid.UUID:
    row = Account(provider="gmail", email="student@example.edu", role="personal")
    session.add(row)
    session.commit()
    return row.id


def grant(session: Session, account_id: uuid.UUID, **values: object) -> Grant:
    fields: dict[str, object] = {"kinds": ["mark_read"], "days": 30}
    fields.update(values)
    made = create(session, request(account_id=account_id, **fields), now())
    session.commit()
    return made


def mail(
    session: Session,
    account_id: uuid.UUID,
    n: int,
    sender: str = SENDER,
    received: datetime | None = None,
    extracted: bool = True,
) -> Message:
    when = received or now() + timedelta(minutes=n)
    msg = Message(
        account_id=account_id,
        provider_msg_id=f"fakegmail{n:04d}",
        received_at=when,
        sent_at=when,
        from_addr=f"Lists <{sender}>",
        subject="Weekly digest",
        # Bulk mail: a grant acts on nothing else (Issue #107)
        headers={"Authentication-Results": gmail_auth(sender), **BULK},
        label_ids=["INBOX", "UNREAD"],
        body_text="A fictional newsletter.",
    )
    session.add(msg)
    session.flush()
    if extracted:
        session.add(
            ExtractionRun(
                message_id=msg.id,
                prompt_version=PROMPT_VERSION,
                prompt_hash=PROMPT_HASH,
                model="fake-extractor",
                status="ok",
            )
        )
    session.commit()
    return msg


def actions(session: Session) -> list[Action]:
    session.expire_all()
    return list(session.execute(sa.select(Action)).scalars())


@db
def test_new_mail_from_a_granted_sender_is_queued(session: Session) -> None:
    acct = account(session)
    g = grant(session, acct, kinds=["mark_read", "label"], label="Sinan/News")
    msg = mail(session, acct, 1)
    counts = enqueue(session, now() + timedelta(hours=1))
    assert counts.queued == 2
    found = sorted((a.kind, a.target.get("label"), a.status) for a in actions(session))
    assert found == [("label_add", "Sinan/News", "pending"), ("mark_read", None, "pending")]
    assert all(a.grant_id == g.id and a.message_id == msg.id for a in actions(session))
    # Running the step again queues nothing new
    assert enqueue(session, now() + timedelta(hours=1)).queued == 0


@db
def test_mail_that_arrived_before_the_grant_is_left_alone(session: Session) -> None:
    acct = account(session)
    mail(session, acct, 1, received=now() - timedelta(days=1))
    grant(session, acct)
    # Older mail is never even looked at; the Executor's recheck refuses it too
    assert enqueue(session, now() + timedelta(hours=1)).queued == 0
    assert actions(session) == []


@db
@pytest.mark.parametrize("case", ["other_sender", "not_extracted", "has_item"])
def test_mail_the_policy_refuses_is_not_queued(session: Session, case: str) -> None:
    acct = account(session)
    grant(session, acct)
    sender = "other@lists.example.org" if case == "other_sender" else SENDER
    msg = mail(session, acct, 1, sender=sender, extracted=case != "not_extracted")
    if case == "has_item":
        item = Item(kind="notice", title="Fictional notice", status="dismissed")
        session.add(item)
        session.flush()
        run_id = session.execute(
            sa.select(ExtractionRun.id).where(ExtractionRun.message_id == msg.id)
        ).scalar_one()
        session.add(
            ItemVersion(
                item_id=item.id,
                version=1,
                change_type="create",
                actor="extraction",
                after={},
                evidence="A fictional newsletter.",
                message_id=msg.id,
                extraction_run_id=run_id,
            )
        )
        session.commit()
    assert enqueue(session, now() + timedelta(hours=1)).queued == 0
    assert actions(session) == []


@db
def test_going_over_the_cap_pauses_the_grant(session: Session) -> None:
    acct = account(session)
    g = grant(session, acct, cycle_cap=2)
    for n in range(3):
        mail(session, acct, n)
    counts = enqueue(session, now() + timedelta(hours=1))
    assert (counts.queued, counts.paused) == (2, 1)
    session.refresh(g)
    assert g.paused_at is not None
    event = session.execute(
        sa.select(AuditEvent).where(AuditEvent.event_type == "grant.paused")
    ).scalar_one()
    assert (event.actor, event.data["reason"], event.data["waiting"]) == ("worker", "over_cap", 3)
    # A paused grant queues nothing more until the owner resumes it
    assert enqueue(session, now() + timedelta(hours=1)).queued == 0


@db
def test_a_revoked_grant_stops_the_next_action(session: Session) -> None:
    acct = account(session)
    g = grant(session, acct)
    mail(session, acct, 1)
    enqueue(session, now() + timedelta(hours=1))
    revoke(session, g.id, now())
    session.commit()
    fake = FakeActions()
    tick(session, Deps(fake, FakeTokens()), now() + timedelta(hours=1))
    (action,) = actions(session)
    assert (action.status, action.error) == ("refused", "grant_revoked")
    assert fake.writes == []


@db
def test_a_queued_action_runs(session: Session) -> None:
    acct = account(session)
    grant(session, acct, kinds=["label"], label="Sinan/News")
    mail(session, acct, 1)
    enqueue(session, now() + timedelta(hours=1))
    fake = FakeActions()
    tick(session, Deps(fake, FakeTokens()), now() + timedelta(hours=1))
    (action,) = actions(session)
    assert action.status == "succeeded"
    assert "Sinan/News" in fake.labels["fakegmail0001"]


@db
def test_a_grant_scope_never_changes(session: Session) -> None:
    g = grant(session, account(session))
    with pytest.raises(sa.exc.DBAPIError), session.begin_nested():
        session.execute(sa.update(Grant).where(Grant.id == g.id).values(senders=["x@y.org"]))


@db
def test_the_label_must_match_the_kind_in_the_database(session: Session) -> None:
    acct = account(session)
    bad = Grant(
        account_id=acct,
        senders=[SENDER],
        kinds=["mark_read"],
        label="Sinan/News",
        expires_at=now() + timedelta(days=1),
    )
    with pytest.raises(sa.exc.IntegrityError), session.begin_nested():
        session.add(bad)
        session.flush()


# ---- API ----


@pytest.fixture
def client(session: Session) -> Iterator[TestClient]:
    password_hash = hash_password("unused", n=2**4)
    signer = SessionSigner(SECRET, "owner", password_hash)
    auth = Auth("owner", password_hash, signer, LoginLimiter())
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_auth] = lambda: auth
    app.dependency_overrides[get_clock] = lambda: now
    with TestClient(app) as c:
        c.cookies.set(COOKIE, signer.issue(auth.clock()))
        yield c
    app.dependency_overrides.clear()


@db
def test_the_owner_creates_pauses_resumes_and_revokes(client: TestClient, session: Session) -> None:
    acct = account(session)
    body = {
        "account_id": str(acct),
        "senders": ["News@Lists.Example.org"],
        "kinds": ["archive", "label"],
        "label": "Sinan/News",
        "days": 30,
    }
    resp = client.post("/grants", json=body)
    assert resp.status_code == 201
    made = resp.json()
    assert (made["senders"], made["kinds"], made["state"]) == (
        [SENDER],
        ["archive", "label"],
        "active",
    )
    gid = made["id"]
    assert client.post(f"/grants/{gid}/pause").json()["state"] == "paused"
    assert client.post(f"/grants/{gid}/resume").json()["state"] == "active"
    assert client.post(f"/grants/{gid}/revoke").json()["state"] == "revoked"
    assert client.post(f"/grants/{gid}/resume").status_code == 409
    (listed,) = client.get("/grants").json()
    assert listed["state"] == "revoked"
    trail = [e.event_type for e in session.execute(sa.select(AuditEvent)).scalars()]
    assert trail.count("grant.created") == 1 and trail.count("grant.revoked") == 1


@db
@pytest.mark.parametrize(
    "change",
    [{"senders": ["lists.example.org"]}, {"days": 91}, {"kinds": ["label"]}, {"kinds": ["send"]}],
)
def test_the_api_refuses_bad_grants(
    client: TestClient, session: Session, change: dict[str, object]
) -> None:
    body = {
        "account_id": str(account(session)),
        "senders": [SENDER],
        "kinds": ["archive"],
        "days": 30,
    }
    resp = client.post("/grants", json={**body, **change})
    assert resp.status_code == 422
    assert session.execute(sa.select(sa.func.count()).select_from(Grant)).scalar_one() == 0


@db
def test_grant_routes_need_the_login(client: TestClient, session: Session) -> None:
    acct = account(session)
    client.cookies.clear()
    body = {"account_id": str(acct), "senders": [SENDER], "kinds": ["archive"], "days": 30}
    assert client.post("/grants", json=body).status_code == 401
    assert client.get("/grants").status_code == 401
    assert client.post(f"/grants/{uuid.uuid4()}/revoke").status_code == 401


def imports_create(text: str) -> bool:
    """Whether the module imports `create` from app.actions.grants."""
    for line in text.splitlines():
        if line.startswith("from app.actions.grants import"):
            names = line.split("import", 1)[1].replace(",", " ").split()
            if "create" in names:
                return True
    return False


def test_only_the_dashboard_route_creates_grants() -> None:
    """No module but the signed-in API route imports the owner's create."""
    callers = []
    for path in [*REPO.glob("app/**/*.py"), *REPO.glob("apps/**/*.py")]:
        if imports_create(path.read_text(encoding="utf-8")):
            callers.append(path.relative_to(REPO).as_posix())
    assert callers == ["apps/api/grants.py"]
