"""The Executor's Gmail writer (Issue #100; CLAUDE.md rule 4).

A mock Gmail behind httpx.MockTransport records every request. Every ID,
label and token is fictional.
"""

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.providers.actions import ActionError, NoProvider, Routed
from app.providers.fakes import FakeActions
from app.providers.gmail_write import (
    LABELS_URL,
    MESSAGES_URL,
    GmailWriter,
    change_of,
    is_sinan_label,
    message_id,
)

TOKEN = SecretStr("fake-write-access")
GMAIL_ID = "fakegmail0001"


class MockGmail:
    """One mailbox: labels per message and the user's label list."""

    def __init__(self) -> None:
        self.messages: dict[str, set[str]] = {GMAIL_ID: {"UNREAD", "INBOX"}}
        self.labels: list[dict[str, str]] = [{"id": "Label_9", "name": "Personal"}]
        self.requests: list[tuple[str, str, Any]] = []
        self.status: int | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        path = request.url.path
        self.requests.append((request.method, path, body or None))
        assert request.headers["Authorization"] == "Bearer fake-write-access"
        if self.status is not None:
            return httpx.Response(self.status, json={"error": {"code": self.status}})
        prefix = "/gmail/v1/users/me"
        if request.method == "GET" and path == f"{prefix}/labels":
            return httpx.Response(200, json={"labels": self.labels})
        if request.method == "POST" and path == f"{prefix}/labels":
            made = {"id": f"Label_{len(self.labels) + 10}", "name": body["name"]}
            self.labels.append(made)
            return httpx.Response(200, json=made)
        gmail_id = path.split("/")[6]
        found = self.messages[gmail_id]
        if request.method == "GET":
            assert request.url.params["format"] == "minimal"
            return httpx.Response(200, json={"id": gmail_id, "labelIds": sorted(found)})
        assert path.endswith("/modify")
        found |= set(body.get("addLabelIds", []))
        found -= set(body.get("removeLabelIds", []))
        return httpx.Response(200, json={"id": gmail_id, "labelIds": sorted(found)})


@pytest.fixture
def gmail() -> MockGmail:
    return MockGmail()


@pytest.fixture
def writer(gmail: MockGmail) -> GmailWriter:
    return GmailWriter(httpx.Client(transport=httpx.MockTransport(gmail.handler)))


def target(label: str | None = None) -> dict[str, Any]:
    found: dict[str, Any] = {"gmail_id": GMAIL_ID}
    if label is not None:
        found["label"] = label
    return found


# ---- What is allowed (pure) ----


@pytest.mark.parametrize("name", ["Sinan/Newsletters", "Sinan/Read later", "Sinan/a"])
def test_sinan_labels(name: str) -> None:
    assert is_sinan_label(name)


@pytest.mark.parametrize(
    "name",
    [
        "Personal",
        "INBOX",
        "UNREAD",
        "Sinan",
        "Sinan/",
        "Sinan//x",
        "sinan/x",
        "Sinan/\nx",
        "X/Sinan/y",
    ],
)
def test_other_labels_are_not_sinan(name: str) -> None:
    assert not is_sinan_label(name)


@pytest.mark.parametrize(
    ("kind", "label", "adds"),
    [
        ("mark_read", "UNREAD", False),
        ("mark_unread", "UNREAD", True),
        ("archive", "INBOX", False),
        ("unarchive", "INBOX", True),
    ],
)
def test_system_kinds(kind: str, label: str, adds: bool) -> None:
    assert change_of(kind, target()) == (label, adds)


@pytest.mark.parametrize(
    ("kind", "found", "code"),
    [
        ("label_add", target("Personal"), "label_not_allowed"),
        ("label_add", target("INBOX"), "label_not_allowed"),
        ("label_remove", target("STARRED"), "label_not_allowed"),
        ("label_add", target(), "label_not_allowed"),
        ("label_add", {"gmail_id": GMAIL_ID, "label": 7}, "label_not_allowed"),
        ("send", target(), "kind_not_mail"),
        ("trash", target(), "kind_not_mail"),
        ("calendar_create", target(), "kind_not_mail"),
    ],
)
def test_refusals(kind: str, found: dict[str, Any], code: str) -> None:
    with pytest.raises(ActionError) as caught:
        change_of(kind, found)
    assert (caught.value.code, caught.value.transient) == (code, False)


@pytest.mark.parametrize("bad", ["", "../labels", "a/b", "x?y=1", "a" * 65, None, 12])
def test_bad_message_ids(bad: object) -> None:
    with pytest.raises(ActionError) as caught:
        message_id({"gmail_id": bad})
    assert caught.value.code == "bad_message_id"


# ---- Requests ----


@pytest.mark.parametrize("bad", [target("Personal"), {"gmail_id": "../x", "label": "Sinan/x"}])
@pytest.mark.parametrize("method", ["before", "run", "read_back"])
def test_a_refusal_sends_nothing(
    writer: GmailWriter, gmail: MockGmail, bad: dict[str, Any], method: str
) -> None:
    with pytest.raises(ActionError):
        getattr(writer, method)("label_add", bad, TOKEN)
    assert gmail.requests == []


def test_mark_read_removes_unread(writer: GmailWriter, gmail: MockGmail) -> None:
    before = writer.before("mark_read", target(), TOKEN)
    assert before == {"labels": ["INBOX", "UNREAD"]}
    assert writer.run("mark_read", target(), TOKEN) == {}
    assert writer.read_back("mark_read", target(), TOKEN)
    assert gmail.messages[GMAIL_ID] == {"INBOX"}
    modify = [r for r in gmail.requests if r[0] == "POST"]
    assert modify == [
        ("POST", f"/gmail/v1/users/me/messages/{GMAIL_ID}/modify", {"removeLabelIds": ["UNREAD"]})
    ]


def test_archive_then_unarchive(writer: GmailWriter, gmail: MockGmail) -> None:
    writer.run("archive", target(), TOKEN)
    assert "INBOX" not in gmail.messages[GMAIL_ID]
    writer.run("unarchive", target(), TOKEN)
    assert "INBOX" in gmail.messages[GMAIL_ID]


def test_a_missing_sinan_label_is_created_then_added(writer: GmailWriter, gmail: MockGmail) -> None:
    result = writer.run("label_add", target("Sinan/Newsletters"), TOKEN)
    created = gmail.labels[-1]
    assert created["name"] == "Sinan/Newsletters"
    assert result == {"label_id": created["id"]}
    assert created["id"] in gmail.messages[GMAIL_ID]
    assert writer.read_back("label_add", target("Sinan/Newsletters"), TOKEN)
    posts = [(m, p, b) for m, p, b in gmail.requests if m == "POST"]
    assert posts[0] == (
        "POST",
        "/gmail/v1/users/me/labels",
        {
            "name": "Sinan/Newsletters",
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
        },
    )


def test_an_existing_sinan_label_is_reused(writer: GmailWriter, gmail: MockGmail) -> None:
    gmail.labels.append({"id": "Label_77", "name": "Sinan/Newsletters"})
    writer.run("label_add", target("Sinan/Newsletters"), TOKEN)
    writer.run("label_add", target("Sinan/Newsletters"), TOKEN)
    assert [b for m, p, b in gmail.requests if p.endswith("/labels") and m == "POST"] == []
    assert "Label_77" in gmail.messages[GMAIL_ID]


def test_removing_a_missing_label_changes_nothing(writer: GmailWriter, gmail: MockGmail) -> None:
    assert writer.run("label_remove", target("Sinan/Gone"), TOKEN) == {}
    assert [r for r in gmail.requests if r[0] == "POST"] == []
    assert writer.read_back("label_remove", target("Sinan/Gone"), TOKEN)


def test_every_request_is_one_of_the_four(writer: GmailWriter, gmail: MockGmail) -> None:
    for kind in ("mark_read", "mark_unread", "archive", "unarchive"):
        writer.before(kind, target(), TOKEN)
        writer.run(kind, target(), TOKEN)
        writer.read_back(kind, target(), TOKEN)
    for kind in ("label_add", "label_remove"):
        writer.before(kind, target("Sinan/x"), TOKEN)
        writer.run(kind, target("Sinan/x"), TOKEN)
        writer.read_back(kind, target("Sinan/x"), TOKEN)
    prefix = "/gmail/v1/users/me"
    allowed = {
        ("GET", f"{prefix}/messages/{GMAIL_ID}"),
        ("POST", f"{prefix}/messages/{GMAIL_ID}/modify"),
        ("GET", f"{prefix}/labels"),
        ("POST", f"{prefix}/labels"),
    }
    assert {(m, p) for m, p, _ in gmail.requests} <= allowed
    assert MESSAGES_URL.endswith("/users/me/messages") and LABELS_URL.endswith("/users/me/labels")


@pytest.mark.parametrize(
    ("status", "transient"), [(429, True), (503, True), (404, False), (403, False)]
)
def test_errors(writer: GmailWriter, gmail: MockGmail, status: int, transient: bool) -> None:
    gmail.status = status
    with pytest.raises(ActionError) as caught:
        writer.run("mark_read", target(), TOKEN)
    assert (caught.value.code, caught.value.transient) == (f"http_{status}", transient)


def test_a_network_failure_is_transient() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    writer = GmailWriter(httpx.Client(transport=httpx.MockTransport(down)))
    with pytest.raises(ActionError) as caught:
        writer.run("mark_read", target(), TOKEN)
    assert (caught.value.code, caught.value.transient) == ("unreachable", True)


# ---- The fake and the real writer agree ----


SCENARIO = [
    ("mark_read", target()),
    ("archive", target()),
    ("label_add", target("Sinan/Newsletters")),
    ("unarchive", target()),
    ("label_remove", target("Sinan/Newsletters")),
    ("mark_unread", target()),
]


def test_the_fake_and_the_writer_behave_alike(writer: GmailWriter) -> None:
    fake = FakeActions()
    for kind, found in SCENARIO:
        for provider in (fake, writer):
            provider.run(kind, found, TOKEN)
            assert provider.read_back(kind, found, TOKEN)
    for provider in (fake, writer):
        with pytest.raises(ActionError) as caught:
            provider.run("label_add", target("Personal"), TOKEN)
        assert caught.value.code == "label_not_allowed"


def test_the_router_sends_only_mail_kinds_to_the_writer(writer: GmailWriter) -> None:
    routed = Routed(writer)
    routed.run("mark_read", target(), TOKEN)
    for kind in ("calendar_create", "unsubscribe"):
        with pytest.raises(ActionError) as caught:
            routed.run(kind, {"calendar_id": "c"}, TOKEN)
        assert (caught.value.code, caught.value.transient) == ("no_provider", False)
    with pytest.raises(ActionError):
        NoProvider().before("mark_read", target(), TOKEN)
