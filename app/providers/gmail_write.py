"""The Executor's Gmail writer (ADR 0021; Issue #100; CLAUDE.md rule 4).

The only module that writes to Gmail, used only by the Executor with the
sealed write token (`gmail.modify`). It can only:

- mark an email read or unread (remove or add UNREAD),
- archive or unarchive it (remove or add INBOX),
- add or remove a Sinan label, one whose name starts with "Sinan/", and
  create such a label when it does not exist yet (owner, 2026-11-30).

It has no method that sends, deletes, trashes, drafts, imports, or changes
a setting or any other label. Every request it makes is one of these:

    GET  users/me/messages/{id}?format=minimal   (labels, for undo and read-back)
    POST users/me/messages/{id}/modify           (add or remove labels)
    GET  users/me/labels                         (find a Sinan label's ID)
    POST users/me/labels                         (create a "Sinan/..." label)

The CI forbidden-API check (scripts/forbidden_api.py) fails on any other
write in this file, and on any Gmail write outside it. A label outside the
allowed set, or a malformed message ID, is refused before any request.

Errors carry a status code and Google's reason, never a response body.
Needs the owner's line-by-line review (read and write permissions).
"""

import re
from typing import Any

import httpx
from pydantic import SecretStr

from app.providers.actions import ActionError

BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
MESSAGES_URL = f"{BASE}/messages"
LABELS_URL = f"{BASE}/labels"
TIMEOUT = 30.0

SINAN_PREFIX = "Sinan/"
SYSTEM = frozenset({"UNREAD", "INBOX"})
# Gmail message IDs are short and URL-safe; anything else never reaches a URL
MESSAGE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# A label name after the prefix: printable, no slash games or control characters
LABEL_REST = re.compile(r"^[^\x00-\x1f/][^\x00-\x1f]{0,79}$")

# kind -> (system label it adds, system label it removes)
SYSTEM_EFFECTS: dict[str, tuple[str | None, str | None]] = {
    "mark_read": (None, "UNREAD"),
    "mark_unread": ("UNREAD", None),
    "archive": (None, "INBOX"),
    "unarchive": ("INBOX", None),
}
LABEL_KINDS = frozenset({"label_add", "label_remove"})
KINDS = frozenset(SYSTEM_EFFECTS) | LABEL_KINDS


def is_sinan_label(name: str) -> bool:
    """A label Sinan may add, remove or create: "Sinan/" and a short name."""
    if not name.startswith(SINAN_PREFIX):
        return False
    return LABEL_REST.match(name[len(SINAN_PREFIX) :]) is not None


def change_of(kind: str, target: dict[str, Any]) -> tuple[str, bool]:
    """The label a kind changes and whether it adds it. Refuses anything else
    before any request: ActionError, not transient."""
    if kind in SYSTEM_EFFECTS:
        add, remove = SYSTEM_EFFECTS[kind]
        if add is not None:
            return add, True
        if remove is not None:
            return remove, False
    if kind in LABEL_KINDS:
        name = target.get("label")
        if not isinstance(name, str) or not is_sinan_label(name):
            raise ActionError("label_not_allowed", False)
        return name, kind == "label_add"
    raise ActionError("kind_not_mail", False)


def message_id(target: dict[str, Any]) -> str:
    found = target.get("gmail_id")
    if not isinstance(found, str) or not MESSAGE_ID.match(found):
        raise ActionError("bad_message_id", False)
    return found


def failure(resp: httpx.Response) -> ActionError:
    """Map a refused request to a code. 429 and 5xx may pass; others do not."""
    code = resp.status_code
    transient = code == 429 or code >= 500
    return ActionError(f"http_{code}", transient)


class GmailWriter:
    def __init__(self, http: httpx.Client | None = None) -> None:
        self._http = http or httpx.Client(timeout=TIMEOUT)

    def _auth(self, token: SecretStr) -> dict[str, str]:
        return {"Authorization": f"Bearer {token.get_secret_value()}"}

    def _call(self, method: str, url: str, token: SecretStr, **kwargs: Any) -> dict[str, Any]:
        try:
            if method == "GET":
                resp = self._http.get(url, headers=self._auth(token), **kwargs)
            else:
                resp = self._http.post(url, headers=self._auth(token), **kwargs)
        except httpx.HTTPError:
            raise ActionError("unreachable", True) from None
        if resp.status_code != 200:
            raise failure(resp)
        body = resp.json()
        if not isinstance(body, dict):
            raise ActionError("malformed_response", True)
        return body

    def _labels_of(self, gmail_id: str, token: SecretStr) -> set[str]:
        url = f"{MESSAGES_URL}/{gmail_id}"
        body = self._call("GET", url, token, params={"format": "minimal"})
        found = body.get("labelIds", [])
        return {str(x) for x in found} if isinstance(found, list) else set()

    def _label_id(self, name: str, token: SecretStr, create: bool) -> str | None:
        """The ID of a label by name; a Sinan label may be created."""
        if name in SYSTEM:
            return name
        body = self._call("GET", LABELS_URL, token)
        for label in body.get("labels", []):
            if isinstance(label, dict) and label.get("name") == name:
                return str(label["id"])
        if not create:
            return None
        # Only a "Sinan/..." name reaches here (change_of refused the rest)
        made = self._call(
            "POST",
            LABELS_URL,
            token,
            json={
                "name": name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            },
        )
        return str(made["id"])

    def before(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        change_of(kind, target)
        gmail_id = message_id(target)
        return {"labels": sorted(self._labels_of(gmail_id, token))}

    def run(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        label, adds = change_of(kind, target)
        gmail_id = message_id(target)
        label_id = self._label_id(label, token, create=adds)
        if label_id is None:
            # Removing a label that does not exist: nothing to do
            return {}
        field = "addLabelIds" if adds else "removeLabelIds"
        self._call("POST", f"{MESSAGES_URL}/{gmail_id}/modify", token, json={field: [label_id]})
        return {"label_id": label_id} if label not in SYSTEM else {}

    def read_back(self, kind: str, target: dict[str, Any], token: SecretStr) -> bool:
        label, adds = change_of(kind, target)
        gmail_id = message_id(target)
        label_id = self._label_id(label, token, create=False)
        present = label_id is not None and label_id in self._labels_of(gmail_id, token)
        return present if adds else not present
