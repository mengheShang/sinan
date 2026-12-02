"""Calendar events for items (ADR 0021, decisions 3, 7 and 9; Issue #104).

A mock Google Calendar for the writer; FakeActions and a throwaway Postgres
for the flow. Every ID, title and address is fictional.
"""

import json
import logging
import uuid
from datetime import date, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session

from app.actions.calendar import (
    CalendarError,
    NotSettleable,
    Template,
    Templates,
    add,
    follow_due_change,
    in_calendar,
    live_event,
    preview,
    settle,
    template_for,
)
from app.actions.executor import Deps, request_undo, tick
from app.db.item_due import set_due
from app.db.models import Account, Action, Credential, Item, Proposal
from app.providers.actions import ActionError, Routed
from app.providers.calendar_write import CalendarWriter
from app.providers.fakes import FakeActions, FakeTokens
from tests.test_digest import LA, MORNING, seed_item
from tests.test_digest import client as client  # noqa: F401  (fixture)
from tests.test_digest import session as session  # noqa: F401  (fixture)

CALENDAR = "fakesinan@group.calendar.google.com"
TEMPLATES = Templates(
    exam=Template(120, (1440, 120)),
    deadline=Template(30, (2880, 180)),
)
TOKEN = SecretStr("fake-calendar-access")
EVENT = "a" * 64


# ---- Templates (pure) ----


@pytest.mark.parametrize(
    ("title", "template"),
    [
        ("Midterm 2", "exam"),
        ("Final exam review", "exam"),
        ("Quiz 6", "exam"),
        ("Lab 14", "deadline"),
        ("Finalize registration", "deadline"),
    ],
)
def test_the_keyword_rule(title: str, template: str) -> None:
    assert template_for(title) == template


# ---- The writer, against a mock Google Calendar ----


class MockCalendar:
    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        parts = path.split("/")
        assert parts[4] == CALENDAR
        if request.method == "POST":
            body = json.loads(request.content)
            if body["id"] in self.events:
                return httpx.Response(409, json={"error": {"code": 409}})
            self.events[body["id"]] = body
            return httpx.Response(200, json=body)
        event = parts[6]
        if request.method == "GET":
            if event not in self.events:
                return httpx.Response(404, json={})
            return httpx.Response(200, json=self.events[event])
        if request.method == "PATCH":
            self.events[event].update(json.loads(request.content))
            return httpx.Response(200, json=self.events[event])
        assert request.method == "DELETE"
        if self.events.pop(event, None) is None:
            return httpx.Response(410, json={})
        return httpx.Response(204)


@pytest.fixture
def google() -> MockCalendar:
    return MockCalendar()


@pytest.fixture
def writer(google: MockCalendar) -> CalendarWriter:
    return CalendarWriter(httpx.Client(transport=httpx.MockTransport(google.handler)))


FIELDS = {
    "summary": "CS 000 · Lab 14",
    "description": "Due: Friday 11:59pm PT\nAdded by Sinan",
    "start": {"dateTime": "2026-12-04T23:59:00-08:00", "timeZone": "America/Los_Angeles"},
    "end": {"dateTime": "2026-12-05T00:29:00-08:00", "timeZone": "America/Los_Angeles"},
    "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 2880}]},
}


def target(**values: Any) -> dict[str, Any]:
    return {"calendar_id": CALENDAR, "event_id": EVENT, "fields": FIELDS, **values}


def test_create_with_sinans_id_and_a_retry_makes_one_event(
    writer: CalendarWriter, google: MockCalendar
) -> None:
    assert writer.run("calendar_create", target(), TOKEN) == {"event_id": EVENT}
    assert writer.run("calendar_create", target(), TOKEN) == {"event_id": EVENT}
    assert list(google.events) == [EVENT]
    assert writer.read_back("calendar_create", target(), TOKEN)


TWO_REMINDERS = {
    "useDefault": False,
    "overrides": [{"method": "popup", "minutes": 2880}, {"method": "popup", "minutes": 180}],
}


def test_read_back_ignores_the_order_google_returns_reminders_in(
    writer: CalendarWriter, google: MockCalendar
) -> None:
    fields = {**FIELDS, "reminders": TWO_REMINDERS}
    writer.run("calendar_create", target(fields=fields), TOKEN)
    google.events[EVENT]["reminders"]["overrides"].reverse()
    assert writer.read_back("calendar_create", target(fields=fields), TOKEN)


def test_read_back_accepts_no_overrides_key_for_no_reminders(
    writer: CalendarWriter, google: MockCalendar
) -> None:
    fields = {**FIELDS, "reminders": {"useDefault": False, "overrides": []}}
    writer.run("calendar_create", target(fields=fields), TOKEN)
    google.events[EVENT]["reminders"] = {"useDefault": False}
    assert writer.read_back("calendar_create", target(fields=fields), TOKEN)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("summary", "CS 000 · Lab 15"),
        ("description", "Something else"),
        ("reminders", {"useDefault": True}),
        ("reminders", {"useDefault": False, "overrides": [{"method": "popup", "minutes": 60}]}),
    ],
)
def test_read_back_names_the_field_that_differs(
    writer: CalendarWriter,
    google: MockCalendar,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    value: Any,
) -> None:
    # Migration tests run Alembic's fileConfig, which disables existing loggers
    monkeypatch.setattr(logging.getLogger("sinan.executor.calendar"), "disabled", False)
    writer.run("calendar_create", target(), TOKEN)
    google.events[EVENT][key] = value
    caplog.set_level(logging.WARNING, logger="sinan.executor.calendar")
    assert not writer.read_back("calendar_create", target(), TOKEN)
    assert caplog.messages == [f"Calendar read-back differs in: {key}"]
    # The log names the field, never its content
    assert "Lab" not in caplog.text


def test_read_back_of_a_missing_event_fails(writer: CalendarWriter) -> None:
    assert not writer.read_back("calendar_create", target(), TOKEN)


def test_update_and_delete(writer: CalendarWriter, google: MockCalendar) -> None:
    writer.run("calendar_create", target(), TOKEN)
    moved = {**FIELDS, "summary": "CS 000 · Lab 14 (moved)"}
    before = writer.before("calendar_update", target(fields=moved), TOKEN)
    assert before["fields"]["summary"] == "CS 000 · Lab 14"
    writer.run("calendar_update", target(fields=moved), TOKEN)
    assert writer.read_back("calendar_update", target(fields=moved), TOKEN)
    writer.run("calendar_delete", {"calendar_id": CALENDAR, "event_id": EVENT}, TOKEN)
    assert writer.read_back("calendar_delete", {"calendar_id": CALENDAR, "event_id": EVENT}, TOKEN)
    # Deleting again is harmless
    writer.run("calendar_delete", {"calendar_id": CALENDAR, "event_id": EVENT}, TOKEN)


@pytest.mark.parametrize(
    ("bad", "code"),
    [
        ({"calendar_id": "not a calendar"}, "bad_calendar_id"),
        ({"calendar_id": "x@y.org/../../users/me"}, "bad_calendar_id"),
        ({"event_id": "Not-Valid"}, "bad_event_id"),
        ({"fields": {**FIELDS, "attendees": [{"email": "x@y.org"}]}}, "bad_fields"),
        (
            {
                "fields": {
                    **FIELDS,
                    "reminders": {
                        "useDefault": False,
                        "overrides": [{"method": "email", "minutes": 5}],
                    },
                }
            },
            "bad_reminders",
        ),
        ({"fields": {**FIELDS, "reminders": {"useDefault": True}}}, "bad_reminders"),
    ],
)
def test_refusals_send_nothing(
    writer: CalendarWriter, google: MockCalendar, bad: dict[str, Any], code: str
) -> None:
    with pytest.raises(ActionError) as caught:
        writer.run("calendar_create", target(**bad), TOKEN)
    assert caught.value.code == code
    assert google.requests == []


def test_only_event_requests(writer: CalendarWriter, google: MockCalendar) -> None:
    writer.run("calendar_create", target(), TOKEN)
    writer.before("calendar_update", target(), TOKEN)
    writer.run("calendar_update", target(), TOKEN)
    writer.run("calendar_delete", target(), TOKEN)
    prefix = f"/calendar/v3/calendars/{CALENDAR}/events"
    for method, path in google.requests:
        assert path == prefix or path == f"{prefix}/{EVENT}"
        assert method in ("GET", "POST", "PATCH", "DELETE")


def test_the_router_sends_calendar_kinds_to_the_calendar_writer(writer: CalendarWriter) -> None:
    routed = Routed(FakeActions(), calendar=writer)
    assert routed.run("calendar_create", target(), TOKEN) == {"event_id": EVENT}
    with pytest.raises(ActionError):
        routed.run("unsubscribe", {"url": "https://x.org"}, TOKEN)


# ---- The flow (database) ----

db = pytest.mark.db


def calendar_account(session: Session, calendar_id: str | None = CALENDAR) -> uuid.UUID:
    acct = Account(provider="gmail", email="second@example.com", role="personal")
    acct.calendar_id = calendar_id
    session.add(acct)
    session.flush()
    session.add(
        Credential(
            account_id=acct.id,
            purpose="calendar",
            ciphertext=b"\x02sealed-fake-bytes",
            scopes="https://www.googleapis.com/auth/calendar.events openid",
            authorized_at=MORNING,
        )
    )
    session.commit()
    return acct.id


def lab(session: Session, title: str = "Lab 14") -> uuid.UUID:
    return seed_item(session, title, MORNING, due_at=MORNING + timedelta(days=3))


def run(session: Session, fake: FakeActions) -> dict[str, int]:
    return tick(session, Deps(fake, FakeTokens()), MORNING)


def added(session: Session, item_id: uuid.UUID, template: str | None = None) -> Proposal:
    shown = preview(session, item_id, TEMPLATES, LA, template)
    made = add(session, item_id, shown.payload_hash, TEMPLATES, LA, MORNING, template)
    session.commit()
    return made


@db
def test_the_preview_is_exactly_what_is_written(session: Session) -> None:
    calendar_account(session)
    item_id = lab(session)
    shown = preview(session, item_id, TEMPLATES, LA)
    fields = shown.payload["target"]["fields"]
    assert shown.template == "deadline"
    assert fields["summary"] == "CS 000 · Lab 14"
    start = datetime.fromisoformat(fields["start"]["dateTime"])
    end = datetime.fromisoformat(fields["end"]["dateTime"])
    assert start == MORNING + timedelta(days=3)
    assert end - start == timedelta(minutes=30)
    overrides = fields["reminders"]["overrides"]
    assert overrides == [{"method": "popup", "minutes": 2880}, {"method": "popup", "minutes": 180}]
    proposal = added(session, item_id)
    assert (proposal.kind, proposal.status) == ("calendar_create", "approved")
    assert proposal.payload == shown.payload
    assert proposal.payload_hash == shown.payload_hash


@db
def test_the_exam_template(session: Session) -> None:
    calendar_account(session)
    shown = preview(session, lab(session, "Midterm 2"), TEMPLATES, LA)
    fields = shown.payload["target"]["fields"]
    start = datetime.fromisoformat(fields["start"]["dateTime"])
    end = datetime.fromisoformat(fields["end"]["dateTime"])
    assert (shown.template, end - start) == ("exam", timedelta(hours=2))
    assert shown.reminders == [1440, 120]


@db
def test_no_evidence_reaches_the_event(session: Session) -> None:
    calendar_account(session)
    item_id = lab(session)
    fields = preview(session, item_id, TEMPLATES, LA).payload["target"]["fields"]
    # seed_item's evidence and email body
    assert "is due soon" not in json.dumps(fields)
    assert set(fields) == {"summary", "description", "start", "end", "reminders"}


@db
def test_a_changed_dialog_is_refused(session: Session) -> None:
    calendar_account(session)
    item_id = lab(session)
    shown = preview(session, item_id, TEMPLATES, LA)
    with pytest.raises(CalendarError) as caught:
        add(session, item_id, shown.payload_hash, TEMPLATES, LA, MORNING, "exam")
    assert caught.value.code == "changed"


@db
@pytest.mark.parametrize("case", ["needs_review", "no_due", "notice", "no_calendar"])
def test_what_cannot_be_added(session: Session, case: str) -> None:
    if case != "no_calendar":
        calendar_account(session)
    no_due = case == "no_due"
    item_id = seed_item(session, "Read chapter", MORNING) if no_due else lab(session)
    if case in ("needs_review", "notice"):
        values = {"status": "needs_review"} if case == "needs_review" else {"kind": "notice"}
        session.execute(sa.update(Item).where(Item.id == item_id).values(**values))
        session.commit()
    code = {"needs_review": "not_open", "no_due": "no_due", "notice": "notice"}
    with pytest.raises(CalendarError) as caught:
        preview(session, item_id, TEMPLATES, LA)
    assert caught.value.code == code.get(case, "no_calendar")


@db
def test_the_executor_writes_one_event_even_on_a_retry(session: Session) -> None:
    calendar_account(session)
    item_id = lab(session)
    proposal = added(session, item_id)
    fake = FakeActions()
    run(session, fake)
    run(session, fake)
    event_id = proposal.payload["target"]["event_id"]
    assert list(fake.events) == [event_id]
    # Running the same create again finds the event instead of a second one
    fake.run("calendar_create", proposal.payload["target"], TOKEN)
    assert list(fake.events) == [event_id]
    assert live_event(session, item_id) is not None
    with pytest.raises(CalendarError) as caught:
        added(session, item_id)
    assert caught.value.code == "already_added"


@db
def test_any_other_calendar_is_refused(session: Session) -> None:
    acct = calendar_account(session)
    item_id = lab(session)
    proposal = added(session, item_id)
    # The configured calendar changed after the dialog
    session.execute(
        sa.update(Account)
        .where(Account.id == acct)
        .values(calendar_id="other@group.calendar.google.com")
    )
    session.commit()
    fake = FakeActions()
    run(session, fake)
    (action,) = session.execute(sa.select(Action)).scalars()
    assert (action.status, action.error) == ("refused", "calendar_not_allowed")
    assert fake.events == {}
    assert proposal.kind == "calendar_create"


@db
def test_a_new_due_time_moves_the_event(session: Session) -> None:
    calendar_account(session)
    item_id = lab(session)
    added(session, item_id)
    fake = FakeActions()
    run(session, fake)
    set_due(session, item_id, date(2026, 12, 10), None, LA)
    moved = follow_due_change(session, item_id, LA, MORNING)
    session.commit()
    assert moved is not None
    assert (moved.kind, moved.status) == ("calendar_update", "approved")
    run(session, fake)
    (event,) = fake.events.values()
    start = datetime.fromisoformat(str(event["start"]["dateTime"]))  # type: ignore[index]
    end = datetime.fromisoformat(str(event["end"]["dateTime"]))  # type: ignore[index]
    assert start.date() == date(2026, 12, 10)
    assert end - start == timedelta(minutes=30)
    # No event: nothing follows
    assert follow_due_change(session, lab(session, "Lab 15"), LA, MORNING) is None


@db
def test_undo_deletes_the_event_sinan_made(session: Session) -> None:
    calendar_account(session)
    item_id = lab(session)
    added(session, item_id)
    fake = FakeActions()
    run(session, fake)
    created = session.execute(
        sa.select(Action).where(Action.kind == "calendar_create")
    ).scalar_one()
    request_undo(session, created.id)
    run(session, fake)
    assert fake.events == {}
    assert live_event(session, item_id) is None
    # Adding again makes a fresh event with a new ID
    again = added(session, item_id)
    assert again.payload["target"]["event_id"] != created.target["event_id"]


# ---- An add Sinan could not confirm (Issue #140) ----


def unconfirmed(session: Session, fake: FakeActions) -> tuple[uuid.UUID, Action]:
    """An add whose event was written but whose read-back failed."""
    calendar_account(session)
    item_id = lab(session)
    added(session, item_id)
    fake.wrong_read_back = True
    run(session, fake)
    fake.wrong_read_back = False
    action = session.execute(sa.select(Action).where(Action.kind == "calendar_create")).scalar_one()
    assert (action.status, action.error) == ("needs_confirmation", "readback_mismatch")
    return item_id, action


def refused_code(session: Session, item_id: uuid.UUID) -> str:
    with pytest.raises(CalendarError) as caught:
        preview(session, item_id, TEMPLATES, LA)
    return caught.value.code


@db
def test_an_add_cannot_be_repeated_before_it_settles(session: Session) -> None:
    calendar_account(session)
    item_id = lab(session)
    shown = preview(session, item_id, TEMPLATES, LA)
    added(session, item_id)
    # Approved, not yet run
    assert refused_code(session, item_id) == "unsettled"
    with pytest.raises(CalendarError):
        add(session, item_id, shown.payload_hash, TEMPLATES, LA, MORNING)


@db
def test_an_unconfirmed_add_blocks_another(session: Session) -> None:
    fake = FakeActions()
    item_id, _ = unconfirmed(session, fake)
    assert refused_code(session, item_id) == "unsettled"
    assert item_id not in in_calendar(session)
    assert len(fake.events) == 1


@db
def test_the_owner_finds_the_event(session: Session) -> None:
    fake = FakeActions()
    item_id, action = unconfirmed(session, fake)
    settle(session, action.id, present=True)
    session.commit()
    assert (action.status, action.error) == ("succeeded", None)
    proposal = session.get(Proposal, action.proposal_id)
    assert proposal is not None and proposal.status == "executed"
    assert item_id in in_calendar(session)
    assert live_event(session, item_id) is not None
    shown = preview(session, item_id, TEMPLATES, LA)
    with pytest.raises(CalendarError, match="already_added"):
        add(session, item_id, shown.payload_hash, TEMPLATES, LA, MORNING)
    session.rollback()
    # Undo deletes the event Sinan wrote
    request_undo(session, action.id)
    run(session, fake)
    assert fake.events == {}


@db
def test_the_owner_does_not_find_the_event(session: Session) -> None:
    fake = FakeActions()
    item_id, action = unconfirmed(session, fake)
    settle(session, action.id, present=False)
    session.commit()
    assert (action.status, action.error) == ("failed", "owner_not_found")
    assert item_id not in in_calendar(session)
    # It can be added again, as a new event
    again = added(session, item_id)
    assert again.payload["target"]["event_id"] != action.target["event_id"]


@db
def test_an_answer_counts_once(session: Session) -> None:
    fake = FakeActions()
    _, action = unconfirmed(session, fake)
    settle(session, action.id, present=True)
    session.commit()
    for present in (True, False):
        with pytest.raises(NotSettleable):
            settle(session, action.id, present=present)
        session.rollback()
    with pytest.raises(NotSettleable):
        settle(session, uuid.uuid4(), present=True)


# ---- API ----


@db
def test_the_api_preview_and_add(client: TestClient, session: Session) -> None:
    calendar_account(session)
    item_id = lab(session)
    shown = client.get(f"/items/{item_id}/calendar").json()
    assert shown["template"] == "deadline"
    assert shown["reminders"] == [2880, 180]
    body = {"template": "deadline", "reminders": [2880, 180], "payload_hash": shown["payload_hash"]}
    assert client.post(f"/items/{item_id}/calendar", json=body).status_code == 201
    wrong = {**body, "reminders": [60]}
    assert client.post(f"/items/{item_id}/calendar", json=wrong).status_code == 409


@db
def test_the_api_calendar_id(client: TestClient, session: Session) -> None:
    acct = calendar_account(session, calendar_id=None)
    url = f"/accounts/{acct}/calendar-id"
    assert client.post(url, json={"calendar_id": "not a calendar"}).status_code == 422
    assert client.post(url, json={"calendar_id": CALENDAR}).json() == {"calendar_id": CALENDAR}
    assert client.post(url, json={"calendar_id": ""}).json() == {"calendar_id": None}


@db
def test_calendar_routes_need_the_login(client: TestClient) -> None:
    client.cookies.clear()
    missing = uuid.uuid4()
    assert client.get(f"/items/{missing}/calendar").status_code == 401
    assert client.post(f"/accounts/{missing}/calendar-id", json={}).status_code == 401


@db
def test_the_api_settles_an_unconfirmed_add(client: TestClient, session: Session) -> None:
    fake = FakeActions()
    item_id, action = unconfirmed(session, fake)
    resp = client.get(f"/items/{item_id}/calendar")
    assert resp.status_code == 409
    assert "Check Google Calendar" in resp.json()["detail"]
    resp = client.post(f"/actions/{action.id}/settle", json={"present": True})
    assert resp.json() == {"status": "succeeded"}
    # Answered once
    resp = client.post(f"/actions/{action.id}/settle", json={"present": False})
    assert resp.status_code == 409
    session.expire_all()
    assert session.get(Action, action.id).status == "succeeded"  # type: ignore[union-attr]
