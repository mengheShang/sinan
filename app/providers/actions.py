"""External writes the Executor makes, behind one interface (ADR 0021).

Only the Executor holds an ActionProvider. Each call gets the action's kind,
its target (provider IDs from the action row) and a fresh access token. A
provider never sends, deletes or changes settings: the Gmail kinds only add
or remove UNREAD, INBOX or a Sinan label (Issue #100), the calendar kinds
touch only the Sinan calendar (Issue #104), and unsubscribe is one POST
(Issue #106).

Errors carry a short code and say whether trying again may help. They
never quote a token, a message or a provider's response body.
"""

import uuid
from typing import Any, Protocol

from pydantic import SecretStr


class ActionError(Exception):
    """The call failed. `transient` errors (network, rate limit, 5xx) may be
    retried; others (refused, not found) fail the action at once."""

    def __init__(self, code: str, transient: bool) -> None:
        super().__init__(code)
        self.code = code
        self.transient = transient


class UncertainError(ActionError):
    """The request may have reached the provider, but whether it took effect
    is unknown (a redirect, a 5xx, a timeout after sending). Never retried:
    the owner confirms it (Issue #106)."""

    def __init__(self, code: str) -> None:
        super().__init__(code, transient=False)


class ActionProvider(Protocol):
    def before(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        """What an undo needs, read before acting (labels, event fields).
        Raises ActionError."""
        ...

    def run(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        """Make the write. Returns provider IDs it created, never content.
        Raises ActionError."""
        ...

    def read_back(self, kind: str, target: dict[str, Any], token: SecretStr) -> bool:
        """Whether the write is now in effect. Raises ActionError."""
        ...


class TokenSource(Protocol):
    """Access tokens for the Executor's sealed write and calendar tokens."""

    def access_token(self, account_id: uuid.UUID, purpose: str) -> SecretStr:
        """A fresh access token. Raises ReauthRequiredError when the stored
        token is missing, does not open, or Google refused it; raises
        OAuthError for other failures."""
        ...


class NoProvider:
    """Stands in for a provider that does not exist yet: every call fails at
    once, so the action is marked failed and never retried."""

    def before(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        raise ActionError("no_provider", False)

    def run(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        raise ActionError("no_provider", False)

    def read_back(self, kind: str, target: dict[str, Any], token: SecretStr) -> bool:
        raise ActionError("no_provider", False)


# Kinds each provider handles
MAIL = frozenset({"mark_read", "mark_unread", "label_add", "label_remove", "archive", "unarchive"})


CALENDAR = frozenset({"calendar_create", "calendar_update", "calendar_delete"})


class Routed:
    """Sends mail kinds to the Gmail writer, calendar kinds to the calendar
    writer, and every other kind (unsubscribe) to `other`; a kind with no
    provider fails at once."""

    def __init__(
        self,
        mail: ActionProvider,
        other: ActionProvider | None = None,
        calendar: ActionProvider | None = None,
    ) -> None:
        self._mail = mail
        self._calendar = calendar or NoProvider()
        self._other = other or NoProvider()

    def _for(self, kind: str) -> ActionProvider:
        if kind in MAIL:
            return self._mail
        if kind in CALENDAR:
            return self._calendar
        return self._other

    def before(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        return self._for(kind).before(kind, target, token)

    def run(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        return self._for(kind).run(kind, target, token)

    def read_back(self, kind: str, target: dict[str, Any], token: SecretStr) -> bool:
        return self._for(kind).read_back(kind, target, token)
