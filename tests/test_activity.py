"""The home page's "Sinan did this" list and its Undo (Issue #103).

Fictional mail and addresses, FakeActions and FakeTokens only.
"""

import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.actions.executor import Deps, tick
from app.actions.grant_queue import enqueue
from app.actions.grants import pause_over_cap
from app.db.activity import paused_grants, recent_actions, subject_of
from app.db.models import Action
from app.providers.fakes import FakeActions, FakeTokens
from tests.test_grants import account, grant, mail, now
from tests.test_grants import client as client  # noqa: F401  (fixture)
from tests.test_grants import session as session  # noqa: F401  (fixture)

pytestmark = pytest.mark.db


def ran(session: Session, kinds: list[str], label: str | None = None) -> FakeActions:
    """One granted email, queued and run by the Executor."""
    acct = account(session)
    values: dict[str, object] = {"kinds": kinds}
    if label is not None:
        values["label"] = label
    grant(session, acct, **values)
    mail(session, acct, 1)
    enqueue(session, now() + timedelta(hours=1))
    fake = FakeActions()
    tick(session, Deps(fake, FakeTokens()), now() + timedelta(hours=1))
    return fake


def run(session: Session, fake: FakeActions) -> None:
    tick(session, Deps(fake, FakeTokens()), now() + timedelta(hours=1))


def test_each_action_is_listed_once(session: Session) -> None:
    ran(session, ["mark_read", "archive"])
    views = recent_actions(session, now() + timedelta(hours=2))
    assert sorted(v.kind for v in views) == ["archive", "mark_read"]
    assert {v.status for v in views} == {"succeeded"}
    assert {v.source for v in views} == {"grant"}
    assert all(v.subject == "Weekly digest" and v.can_undo for v in views)


def test_refused_pending_and_old_actions_are_not_listed(session: Session) -> None:
    ran(session, ["archive"])
    (action,) = session.execute(sa.select(Action)).scalars()
    # Too old for the 7-day window
    assert recent_actions(session, now() + timedelta(days=8)) == []
    # A refused action is the policy working, not something Sinan did
    session.execute(sa.text("ALTER TABLE actions DISABLE TRIGGER USER"))
    session.execute(sa.update(Action).where(Action.id == action.id).values(status="refused"))
    session.execute(sa.text("ALTER TABLE actions ENABLE TRIGGER USER"))
    session.commit()
    assert recent_actions(session, now() + timedelta(hours=2)) == []


def test_undo_restores_the_previous_labels(client: TestClient, session: Session) -> None:
    fake = ran(session, ["archive"])
    assert "INBOX" not in fake.labels["fakegmail0001"]
    ((view,),) = [recent_actions(session, now() + timedelta(hours=2))]
    resp = client.post(f"/actions/{view.id}/undo")
    assert resp.status_code == 200
    run(session, fake)
    assert "INBOX" in fake.labels["fakegmail0001"]
    (after,) = recent_actions(session, now() + timedelta(hours=2))
    # The undo shows on the action it reverts, not as an entry of its own
    assert (after.id, after.undo_status, after.can_undo) == (view.id, "succeeded", False)


def test_undoing_twice_takes_effect_once(client: TestClient, session: Session) -> None:
    fake = ran(session, ["mark_read"])
    (view,) = recent_actions(session, now() + timedelta(hours=2))
    first = client.post(f"/actions/{view.id}/undo").json()
    second = client.post(f"/actions/{view.id}/undo").json()
    assert first["undo_id"] == second["undo_id"]
    run(session, fake)
    run(session, fake)
    assert [w for w in fake.writes if w[0] == "mark_unread"] == [("mark_unread", "fakegmail0001")]


def test_a_label_undo_removes_that_label(client: TestClient, session: Session) -> None:
    fake = ran(session, ["label"], label="Sinan/News")
    assert "Sinan/News" in fake.labels["fakegmail0001"]
    (view,) = recent_actions(session, now() + timedelta(hours=2))
    assert view.grant_label == "Sinan/News"
    client.post(f"/actions/{view.id}/undo")
    run(session, fake)
    assert "Sinan/News" not in fake.labels["fakegmail0001"]


def test_a_failed_action_offers_no_undo(client: TestClient, session: Session) -> None:
    acct = account(session)
    grant(session, acct, kinds=["archive"])
    mail(session, acct, 1)
    enqueue(session, now() + timedelta(hours=1))
    fake = FakeActions()
    from app.providers.actions import ActionError

    fake.errors = [ActionError("not_found", False)]
    run(session, fake)
    (view,) = recent_actions(session, now() + timedelta(hours=2))
    assert (view.status, view.error, view.can_undo) == ("failed", "not_found", False)
    assert client.post(f"/actions/{view.id}/undo").status_code == 409


def test_paused_grants_are_listed_with_their_reason(session: Session) -> None:
    acct = account(session)
    g = grant(session, acct)
    pause_over_cap(session, g.id, now(), 25)
    session.commit()
    (paused,) = paused_grants(session, now() + timedelta(hours=1))
    assert (paused.id, paused.reason) == (g.id, "over_cap")


def test_the_api_lists_activity(client: TestClient, session: Session) -> None:
    ran(session, ["archive"])
    body = client.get("/activity").json()
    # The test client's clock is now(), within the 7-day window
    (action,) = body["actions"]
    assert (action["kind"], action["source"], action["can_undo"]) == ("archive", "grant", True)
    assert action["sender"] == "Lists <news@lists.example.org>"
    assert body["paused_grants"] == []
    assert "fictional newsletter" not in str(body)


def test_the_routes_need_the_login(client: TestClient) -> None:
    client.cookies.clear()
    assert client.get("/activity").status_code == 401
    assert client.post(f"/actions/{uuid.uuid4()}/undo").status_code == 401


def test_an_unknown_action_cannot_be_undone(client: TestClient) -> None:
    assert client.post(f"/actions/{uuid.uuid4()}/undo").status_code == 409


# ---- Calendar lines ----


def calendar_action(kind: str, target: dict[str, object]) -> Action:
    return Action(kind=kind, target=target, status="succeeded")


def test_a_calendar_line_names_the_event_it_wrote() -> None:
    fields = {"summary": "CS 000 · Lab 14"}
    action = calendar_action("calendar_create", {"event_id": "a" * 64, "fields": fields})
    assert subject_of(action, None) == "CS 000 · Lab 14"


def test_an_email_line_keeps_the_email_subject() -> None:
    action = calendar_action("mark_read", {"fields": {"summary": "Not this"}})
    assert subject_of(action, "Weekly digest") == "Weekly digest"
    assert subject_of(action, None) is None


def test_a_calendar_line_without_fields_has_no_subject() -> None:
    action = calendar_action("calendar_delete", {"event_id": "a" * 64})
    assert subject_of(action, None) is None
