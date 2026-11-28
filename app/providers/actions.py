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
