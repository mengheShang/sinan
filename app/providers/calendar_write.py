"""The Executor's calendar writer (ADR 0021, decisions 3, 7 and 9; Issue #104).

Used only by the Executor, with the sealed calendar token (`calendar.events`).
It can only create, update or delete one event at a time, by an ID Sinan
chose, on a calendar ID it is given. Every request it makes is one of:

    POST   calendars/{calendar}/events            (create, with Sinan's event ID)
    GET    calendars/{calendar}/events/{event}    (undo data and read-back)
    PATCH  calendars/{calendar}/events/{event}    (update the fields Sinan wrote)
    DELETE calendars/{calendar}/events/{event}    (undo a create)

Which calendar it may write to is decided before it is called: the
Executor's recheck refuses any calendar action whose calendar is not the
account's configured `calendar_id` (migration 0013). This module refuses a
malformed calendar or event ID, an event field outside the set Sinan
writes, and any reminder that is not a pop-up, before any request.

The event ID is the action's idempotency key (hex, which is valid base32hex),
so a retried create finds its event instead of making a second one: a
"duplicate" answer counts as done, and the read-back confirms it.

Errors carry a status code only, never a response body.
Needs the owner's line-by-line review (read and write permissions).
"""

import logging
import re
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from app.providers.actions import ActionError

log = logging.getLogger("sinan.executor.calendar")

BASE = "https://www.googleapis.com/calendar/v3/calendars"
TIMEOUT = 30.0

CALENDAR_ID = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$")
# Google event IDs: base32hex characters, 5 to 1024 of them
EVENT_ID = re.compile(r"^[a-v0-9]{5,1024}$")
FIELDS = frozenset({"summary", "description", "start", "end", "reminders"})
KINDS = frozenset({"calendar_create", "calendar_update", "calendar_delete"})
MAX_MINUTES = 40320  # Google's limit: four weeks


def ids(target: dict[str, Any]) -> tuple[str, str]:
    calendar = target.get("calendar_id")
    event = target.get("event_id")
    if not isinstance(calendar, str) or len(calendar) > 254 or not CALENDAR_ID.match(calendar):
        raise ActionError("bad_calendar_id", False)
    if not isinstance(event, str) or not EVENT_ID.match(event):
        raise ActionError("bad_event_id", False)
    return calendar, event


def check_reminders(reminders: Any) -> None:
    if not isinstance(reminders, dict) or reminders.get("useDefault") is not False:
        raise ActionError("bad_reminders", False)
    overrides = reminders.get("overrides", [])
    if not isinstance(overrides, list) or len(overrides) > 5:
        raise ActionError("bad_reminders", False)
    for one in overrides:
        if not isinstance(one, dict) or one.get("method") != "popup":
            raise ActionError("bad_reminders", False)
        minutes = one.get("minutes")
        if not isinstance(minutes, int) or not 0 <= minutes <= MAX_MINUTES:
            raise ActionError("bad_reminders", False)


def fields_of(target: dict[str, Any]) -> dict[str, Any]:
    """The event fields Sinan writes; anything else is refused."""
    fields = target.get("fields")
    if not isinstance(fields, dict) or not fields or not set(fields) <= FIELDS:
        raise ActionError("bad_fields", False)
    if "reminders" in fields:
        check_reminders(fields["reminders"])
    return fields


def failure(resp: httpx.Response) -> ActionError:
    code = resp.status_code
    return ActionError(f"http_{code}", code == 429 or code >= 500)


def reminder_set(reminders: Any) -> tuple[Any, list[tuple[str, int]]] | None:
    """Reminders as Google may return them: overrides in any order, and no
    `overrides` key when there are none."""
    if not isinstance(reminders, dict):
        return None
    overrides = reminders.get("overrides", [])
    if not isinstance(overrides, list) or not all(isinstance(o, dict) for o in overrides):
        return None
    pairs = sorted((str(o.get("method")), minutes_of(o)) for o in overrides)
    return reminders.get("useDefault"), pairs


def minutes_of(override: dict[str, Any]) -> int:
    minutes = override.get("minutes")
    return minutes if isinstance(minutes, int) else -1


def same_field(key: str, found: Any, wanted: Any) -> bool:
    if key in ("start", "end"):
        # Google may rewrite the offset or zone; the time was checked before
        if not isinstance(found, dict) or not isinstance(wanted, dict):
            return False
        return found.get("dateTime") is not None and wanted.get("dateTime") is not None
    if key == "reminders":
        expected = reminder_set(wanted)
        return expected is not None and reminder_set(found) == expected
    return bool(found == wanted)


def differing(event: dict[str, Any], fields: dict[str, Any]) -> list[str]:
    """The names of the fields Sinan wrote that the event does not hold."""
    return [key for key, wanted in fields.items() if not same_field(key, event.get(key), wanted)]


class CalendarWriter:
    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or httpx.Client(timeout=TIMEOUT)

    def _auth(self, token: SecretStr) -> dict[str, str]:
        return {"Authorization": f"Bearer {token.get_secret_value()}"}

    def _url(self, calendar: str, event: str | None = None) -> str:
        url = f"{BASE}/{quote(calendar, safe='@')}/events"
        return url if event is None else f"{url}/{event}"

    def _send(self, method: str, url: str, token: SecretStr, **kwargs: Any) -> httpx.Response:
        try:
            return self._http.request(method, url, headers=self._auth(token), **kwargs)
        except httpx.HTTPError:
            raise ActionError("unreachable", True) from None

    def _event(self, calendar: str, event: str, token: SecretStr) -> dict[str, Any] | None:
        """The event, or None when it does not exist or was deleted."""
        resp = self._send("GET", self._url(calendar, event), token)
        if resp.status_code in (404, 410):
            return None
        if resp.status_code != 200:
            raise failure(resp)
        body = resp.json()
        if not isinstance(body, dict) or body.get("status") == "cancelled":
            return None
        return body

    def before(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        if kind not in KINDS:
            raise ActionError("kind_not_calendar", False)
        calendar, event = ids(target)
        if kind == "calendar_create":
            return {}
        found = self._event(calendar, event, token) or {}
        return {"fields": {k: found[k] for k in FIELDS if k in found}}

    def run(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        if kind not in KINDS:
            raise ActionError("kind_not_calendar", False)
        calendar, event = ids(target)
        if kind == "calendar_delete":
            resp = self._send("DELETE", self._url(calendar, event), token)
            if resp.status_code in (200, 204, 404, 410):
                return {}
            raise failure(resp)
        fields = fields_of(target)
        if kind == "calendar_create":
            body = {"id": event, **fields}
            resp = self._send("POST", self._url(calendar), token, json=body)
            # 409: a retry finds the event its first try made
            if resp.status_code in (200, 409):
                return {"event_id": event}
            raise failure(resp)
        resp = self._send("PATCH", self._url(calendar, event), token, json=fields)
        if resp.status_code != 200:
            raise failure(resp)
        return {}

    def read_back(self, kind: str, target: dict[str, Any], token: SecretStr) -> bool:
        if kind not in KINDS:
            raise ActionError("kind_not_calendar", False)
        calendar, event = ids(target)
        found = self._event(calendar, event, token)
        if kind == "calendar_delete":
            return found is None
        if found is None:
            log.warning("Calendar read-back: the event is missing")
            return False
        keys = differing(found, fields_of(target))
        if keys:
            # Field names only, never their content
            log.warning("Calendar read-back differs in: %s", ", ".join(keys))
        return not keys
