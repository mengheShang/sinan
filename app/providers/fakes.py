"""In-memory fakes for tests and demo mode. They never touch the network."""

import uuid
from dataclasses import replace
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from pydantic import SecretStr

from app.providers.actions import ActionError
from app.providers.gmail_write import change_of, message_id
from app.providers.mail import (
    HistoryChanges,
    HistoryExpiredError,
    MailMessage,
    MailProfile,
    MessageNotFoundError,
)
from app.providers.oauth import (
    EMAIL_ASKED,
    EMAIL_GRANTED,
    READ_SCOPE,
    OAuthError,
    ReauthRequiredError,
    TokenGrant,
    pkce_challenge,
)

EMPTY_RESULT = '{"items": []}'
NO_LINK = '{"target": null}'


class FakeMailReader:
    """A mailbox held in memory.

    Each message gets the next history ID when it is added, starting at 1.
    Call `expire_history_before` to make older cursors fail like Gmail's 404.
    """

    def __init__(self, email: str, messages: list[MailMessage] | None = None) -> None:
        self.email = email
        self._messages: list[MailMessage] = []
        self._oldest_valid = 0
        # Messages read in Gmail since the last history call
        self._read: list[str] = []
        for msg in messages or []:
            self.add(msg)

    def add(self, msg: MailMessage) -> None:
        self._messages.append(msg)

    def read_in_gmail(self, provider_msg_id: str) -> None:
        """The owner opens the email in Gmail: it loses UNREAD."""
        self._read.append(provider_msg_id)

    def expire_history_before(self, history_id: str) -> None:
        self._oldest_valid = int(history_id)

    def get_profile(self) -> MailProfile:
        current = str(len(self._messages))
        return MailProfile(email=self.email, history_id=current)

    def list_history(self, start_history_id: str) -> HistoryChanges:
        start = int(start_history_id)
        if start < self._oldest_valid:
            raise HistoryExpiredError(start_history_id)
        newer = self._messages[start:]
        ids = [m.provider_msg_id for m in newer]
        current = str(len(self._messages))
        read, self._read = self._read, []
        return HistoryChanges(added_ids=ids, history_id=current, read_ids=read)

    def list_message_ids(self, since: datetime) -> list[str]:
        recent = [m for m in self._messages if m.received_at >= since]
        recent.sort(key=lambda m: m.received_at)
        return [m.provider_msg_id for m in recent]

    def get_message(self, provider_msg_id: str) -> MailMessage:
        for msg in self._messages:
            if msg.provider_msg_id == provider_msg_id:
                return replace(msg)
        raise MessageNotFoundError(provider_msg_id)


class FakeExtractor:
    """Returns canned JSON. A response is picked by a marker found in the text."""

    model = "fake-extractor"

    def __init__(self, responses: dict[str, str] | None = None) -> None:
        self._responses = responses or {}
        self.calls: list[str] = []

    def extract(self, prompt: str, text: str) -> str:
        self.calls.append(text)
        for marker, result in self._responses.items():
            if marker in text:
                return result
        return EMPTY_RESULT


class FakeLinkPicker:
    """Returns canned link replies, picked by a marker found in the text.

    With no marker found it answers "no link", so the demo never links a
    change by the model.
    """

    model = "fake-link-picker"

    def __init__(self, responses: dict[str, str] | None = None) -> None:
        self._responses = responses or {}
        self.calls: list[str] = []

    def pick(self, prompt: str, text: str) -> str:
        self.calls.append(text)
        for marker, result in self._responses.items():
            if marker in text:
                return result
        return NO_LINK


NO_SUGGESTION = '{"date": null, "time": null, "quote": null}'


class FakeSuggester:
    """Returns canned due-time suggestions, picked by a marker in the text.

    With no marker found it answers "no due time", so the demo suggests
    nothing unless a reply is given for it.
    """

    model = "fake-suggester"

    def __init__(self, responses: dict[str, str] | None = None) -> None:
        self._responses = responses or {}
        self.calls: list[str] = []

    def suggest(self, prompt: str, text: str) -> str:
        self.calls.append(text)
        for marker, result in self._responses.items():
            if marker in text:
                return result
        return NO_SUGGESTION


class FakeOAuth:
    """A stand-in for Google's consent screen and token endpoint.

    `authorize_url` points straight back at the callback with a code, so the
    demo can run the whole connect flow without a Google account. The fake
    checks PKCE like the real endpoint: the verifier must match the challenge.
    """

    def __init__(
        self,
        email: str,
        redirect_uri: str,
        scopes: frozenset[str] = frozenset({READ_SCOPE}),
    ) -> None:
        self.email = email
        self.redirect_uri = redirect_uri
        self.scopes = scopes
        self._challenges: dict[str, str] = {}
        self._issued = 0
        self.revoked: set[str] = set()
        # (scopes, login_hint) of each consent URL, for tests
        self.asked: list[tuple[tuple[str, ...], str | None]] = []
        # Granted scopes per requested scope set; the fake grants what was
        # asked unless a test sets `scopes` or adds an entry here
        self.grants: dict[tuple[str, ...], frozenset[str]] = {}

    def authorize_url(
        self,
        state: str,
        challenge: str,
        scopes: tuple[str, ...] = (READ_SCOPE,),
        login_hint: str | None = None,
    ) -> str:
        code = f"fake-code-{len(self._challenges)}"
        self._challenges[code] = challenge
        self.asked.append((scopes, login_hint))
        query = urlencode({"state": state, "code": code})
        return f"{self.redirect_uri}?{query}"

    def exchange(self, code: str, verifier: str) -> TokenGrant:
        challenge = self._challenges.pop(code, None)
        if challenge is None or pkce_challenge(verifier) != challenge:
            raise OAuthError("invalid_grant")
        self._issued += 1
        refresh = SecretStr(f"fake-refresh-{self._issued}")
        access = SecretStr(f"fake-access-{self._issued}")
        asked = self.asked[-1][0] if self.asked else (READ_SCOPE,)
        return TokenGrant(refresh, access, self.grants.get(asked, self.granted_for(asked)))

    def granted_for(self, asked: tuple[str, ...]) -> frozenset[str]:
        """What Google reports for a full grant of `asked`; `scopes` for read."""
        if asked == (READ_SCOPE,):
            return self.scopes
        names = {EMAIL_ASKED: EMAIL_GRANTED}
        return frozenset(names.get(s, s) for s in asked)

    def refresh(self, refresh_token: SecretStr) -> SecretStr:
        value = refresh_token.get_secret_value()
        if value in self.revoked or not value.startswith("fake-refresh-"):
            raise ReauthRequiredError("invalid_grant")
        return SecretStr("fake-access-refreshed")

    def mailbox_email(self, access_token: SecretStr) -> str:
        return self.email

    def account_email(self, access_token: SecretStr) -> str:
        return self.email


class FakeActions:
    """An in-memory mailbox, calendar and unsubscribe log for the Executor.

    Mail: each Gmail ID has a set of labels, by default UNREAD and INBOX.
    Calendar: events by ID. Tests can queue errors for the next calls and
    make a read-back disagree.
    """

    def __init__(self) -> None:
        self.labels: dict[str, set[str]] = {}
        self.events: dict[str, dict[str, object]] = {}
        self.unsubscribed: list[str] = []
        # Every write made, as (kind, target key), in order
        self.writes: list[tuple[str, str]] = []
        self.errors: list[ActionError] = []
        self.wrong_read_back = False

    def _labels(self, target: dict[str, Any]) -> set[str]:
        gmail_id = message_id(target)
        return self.labels.setdefault(gmail_id, {"UNREAD", "INBOX"})

    def _fail(self) -> None:
        if self.errors:
            raise self.errors.pop(0)

    def before(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        self._fail()
        if kind in ("calendar_update", "calendar_delete"):
            return {"fields": dict(self.events.get(str(target["event_id"]), {}))}
        if kind.startswith("calendar") or kind == "unsubscribe":
            return {}
        # The same refusals as the real writer, before anything else
        change_of(kind, target)
        return {"labels": sorted(self._labels(target))}

    def run(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        self._fail()
        if kind == "unsubscribe":
            self.unsubscribed.append(str(target["url"]))
            self.writes.append((kind, str(target["url"])))
            return {}
        if kind == "calendar_create":
            # Sinan's own ID when given, like the real writer; a retry finds it
            event_id = str(target.get("event_id") or f"fake-event-{len(self.events) + 1}")
            if event_id in self.events:
                return {"event_id": event_id}
            self.events[event_id] = dict(target["fields"])
            self.writes.append((kind, event_id))
            return {"event_id": event_id}
        if kind == "calendar_update":
            self.events[str(target["event_id"])] = dict(target["fields"])
            self.writes.append((kind, str(target["event_id"])))
            return {}
        if kind == "calendar_delete":
            self.events.pop(str(target["event_id"]), None)
            self.writes.append((kind, str(target["event_id"])))
            return {}
        label, adds = change_of(kind, target)
        labels = self._labels(target)
        if adds:
            labels.add(label)
        else:
            labels.discard(label)
        self.writes.append((kind, message_id(target)))
        return {}

    def read_back(self, kind: str, target: dict[str, Any], token: SecretStr) -> bool:
        self._fail()
        if self.wrong_read_back:
            return False
        if kind == "unsubscribe":
            return True
        if kind == "calendar_create":
            return True
        if kind == "calendar_update":
            return self.events.get(str(target["event_id"])) == dict(target["fields"])
        if kind == "calendar_delete":
            return str(target["event_id"]) not in self.events
        label, adds = change_of(kind, target)
        present = label in self._labels(target)
        return present if adds else not present


class FakeTokens:
    """Access tokens for the Executor without Google. Accounts in
    `refused` behave like a token Google no longer accepts."""

    def __init__(self) -> None:
        self.refused: set[uuid.UUID] = set()
        self.calls: list[tuple[uuid.UUID, str]] = []

    def access_token(self, account_id: uuid.UUID, purpose: str) -> SecretStr:
        self.calls.append((account_id, purpose))
        if account_id in self.refused:
            raise ReauthRequiredError("invalid_grant")
        return SecretStr("fake-executor-access")
