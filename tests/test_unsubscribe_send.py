"""Sending one unsubscribe request (ADR 0021, decision 8; Issue #106).

Against a local HTTPS server (tests/fake_unsubscribe_server.py) for the
fictional host lists.example.org. Every address and URL is fictional or
from a documentation, private or well-known public range.
"""

import ipaddress
import socket
from collections.abc import Iterator

import pytest
from pydantic import SecretStr

from app.providers.actions import ActionError, UncertainError
from app.providers.unsubscribe_send import UnsubscribeSender, is_public
from tests.fake_unsubscribe_server import FakeEndpoint

URL = "https://lists.example.org/unsub/abc123?list=weekly"
TARGET = {"sender": "news@lists.example.org", "domain": "lists.example.org", "url": URL}
NO_TOKEN = SecretStr("")


@pytest.fixture
def endpoint() -> Iterator[FakeEndpoint]:
    server = FakeEndpoint()
    server.start()
    yield server
    server.stop()


def to_local(host: str, port: int) -> list[str]:
    return ["127.0.0.1"]


def anything(address: object) -> bool:
    return True


def sender_for(endpoint: FakeEndpoint, **values: object) -> UnsubscribeSender:
    """A sender pointed at the local server: the name resolves to 127.0.0.1,
    which is allowed here only so the test can reach it."""
    fields: dict[str, object] = {
        "resolve": to_local,
        "allowed": anything,
        "tls": endpoint.client_tls(),
        "port": endpoint.port,
        "timeout": 2.0,
    }
    fields.update(values)
    return UnsubscribeSender(**fields)  # type: ignore[arg-type]


# ---- One request, as RFC 8058 says ----


def test_sends_one_post_without_cookies(endpoint: FakeEndpoint) -> None:
    result = sender_for(endpoint).run("unsubscribe", TARGET, NO_TOKEN)
    assert result == {"status": 200}
    (seen,) = endpoint.seen
    assert seen.method == "POST"
    assert seen.path == "/unsub/abc123?list=weekly"
    assert seen.body == b"List-Unsubscribe=One-Click"
    assert seen.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert seen.headers["Host"].startswith("lists.example.org")
    names = {name.lower() for name in seen.headers}
    assert names.isdisjoint({"cookie", "authorization", "referer"})


def test_a_redirect_is_not_followed(endpoint: FakeEndpoint) -> None:
    endpoint.behaviour.status = 302
    endpoint.behaviour.headers = {"Location": "https://lists.example.org/elsewhere"}
    with pytest.raises(UncertainError) as caught:
        sender_for(endpoint).run("unsubscribe", TARGET, NO_TOKEN)
    assert caught.value.code == "redirected"
    assert not caught.value.transient
    assert len(endpoint.seen) == 1


@pytest.mark.parametrize(
    ("status", "error", "uncertain"),
    [
        (204, None, False),
        (404, "http_404", False),
        (410, "http_410", False),
        (500, "http_500", True),
        (503, "http_503", True),
    ],
)
def test_what_each_status_means(
    endpoint: FakeEndpoint, status: int, error: str | None, uncertain: bool
) -> None:
    endpoint.behaviour.status = status
    sender = sender_for(endpoint)
    if error is None:
        assert sender.run("unsubscribe", TARGET, NO_TOKEN) == {"status": status}
        return
    with pytest.raises(ActionError) as caught:
        sender.run("unsubscribe", TARGET, NO_TOKEN)
    assert caught.value.code == error
    assert isinstance(caught.value, UncertainError) is uncertain
    assert not caught.value.transient
    assert len(endpoint.seen) == 1


def test_a_timeout_after_sending_is_uncertain(endpoint: FakeEndpoint) -> None:
    endpoint.behaviour.delay = 1.5
    with pytest.raises(UncertainError) as caught:
        sender_for(endpoint, timeout=0.3).run("unsubscribe", TARGET, NO_TOKEN)
    assert caught.value.code == "no_response"
    assert len(endpoint.seen) == 1


# ---- Private addresses, including through DNS ----


def test_a_name_resolving_to_loopback_is_refused(endpoint: FakeEndpoint) -> None:
    # The real address rule: lists.example.org "resolves" to 127.0.0.1
    sender = sender_for(endpoint, allowed=is_public)
    with pytest.raises(ActionError) as caught:
        sender.run("unsubscribe", TARGET, NO_TOKEN)
    assert caught.value.code == "private_address"
    assert not caught.value.transient
    assert endpoint.seen == []


def test_one_private_address_in_the_answer_refuses_it(endpoint: FakeEndpoint) -> None:
    def mixed(host: str, port: int) -> list[str]:
        return ["1.1.1.1", "10.0.0.7"]

    sender = sender_for(endpoint, resolve=mixed, allowed=is_public)
    with pytest.raises(ActionError) as caught:
        sender.run("unsubscribe", TARGET, NO_TOKEN)
    assert caught.value.code == "private_address"
    assert endpoint.seen == []


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",  # noqa: S104 (an address to refuse, not a bind)
        "224.0.0.1",
        "192.0.2.10",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
    ],
)
def test_non_public_addresses(address: str) -> None:
    assert not is_public(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", ["1.1.1.1", "8.8.4.4", "2606:4700:4700::1111"])
def test_public_addresses(address: str) -> None:
    assert is_public(ipaddress.ip_address(address))


def test_a_zoned_link_local_answer_is_refused(endpoint: FakeEndpoint) -> None:
    def zoned(host: str, port: int) -> list[str]:
        return ["fe80::1%eth0"]

    with pytest.raises(ActionError) as caught:
        sender_for(endpoint, resolve=zoned, allowed=is_public).run("unsubscribe", TARGET, NO_TOKEN)
    assert caught.value.code == "private_address"


# ---- Nothing sent: may be tried again ----


def test_a_failed_lookup_may_be_retried(endpoint: FakeEndpoint) -> None:
    def broken(host: str, port: int) -> list[str]:
        raise socket.gaierror("fictional failure")

    def empty(host: str, port: int) -> list[str]:
        return []

    for resolve in (broken, empty):
        with pytest.raises(ActionError) as caught:
            sender_for(endpoint, resolve=resolve).run("unsubscribe", TARGET, NO_TOKEN)
        assert caught.value.code == "dns_error"
        assert caught.value.transient
    assert endpoint.seen == []


def test_a_refused_connection_may_be_retried(endpoint: FakeEndpoint) -> None:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()
    with pytest.raises(ActionError) as caught:
        sender_for(endpoint, port=closed_port).run("unsubscribe", TARGET, NO_TOKEN)
    assert caught.value.code == "connect_error"
    assert caught.value.transient


def test_a_certificate_for_another_host_is_refused(endpoint: FakeEndpoint) -> None:
    # The server's certificate names lists.example.org only
    other = {**TARGET, "url": "https://news.example.org/unsub/abc123"}
    with pytest.raises(ActionError) as caught:
        sender_for(endpoint).run("unsubscribe", other, NO_TOKEN)
    assert caught.value.code == "tls_error"
    assert not caught.value.transient
    assert endpoint.seen == []


# ---- What it refuses before any lookup ----


@pytest.mark.parametrize(
    "url",
    [
        "http://lists.example.org/unsub",
        "https://lists.example.org:8443/unsub",
        "https://user@lists.example.org/unsub",
        "https://10.0.0.1/unsub",
        "https://intranet/unsub",
        "",
    ],
)
def test_bad_urls_are_refused(endpoint: FakeEndpoint, url: str) -> None:
    looked_up: list[str] = []

    def spy(host: str, port: int) -> list[str]:
        looked_up.append(host)
        return ["127.0.0.1"]

    with pytest.raises(ActionError) as caught:
        sender_for(endpoint, resolve=spy).run("unsubscribe", {**TARGET, "url": url}, NO_TOKEN)
    assert caught.value.code == "bad_url"
    assert looked_up == []
    assert endpoint.seen == []


def test_only_unsubscribe_is_handled(endpoint: FakeEndpoint) -> None:
    sender = sender_for(endpoint)
    for call in (sender.before, sender.run, sender.read_back):
        with pytest.raises(ActionError) as caught:
            call("mark_read", TARGET, NO_TOKEN)
        assert caught.value.code == "wrong_kind"
    assert sender.before("unsubscribe", TARGET, NO_TOKEN) == {}
    assert sender.read_back("unsubscribe", TARGET, NO_TOKEN) is True
    assert endpoint.seen == []
