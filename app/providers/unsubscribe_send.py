"""Sends one approved one-click unsubscribe request (RFC 8058; ADR 0021,
decision 8; Issue #106). Executor only.

One request, made like this:

- The URL must still pass app.extraction.unsubscribe.url_refusal: HTTPS,
  a host name, no user info, port 443.
- The host is resolved here, and every address it resolves to must be
  public. A private, loopback, link-local, shared or reserved address
  anywhere in the answer refuses the request, so a name cannot point Sinan
  at the local network.
- The connection goes to the address that was checked, never to a second
  lookup, so the name cannot change in between. TLS still checks the
  certificate against the host name, and Host names it.
- One POST with the body `List-Unsubscribe=One-Click`, no cookies, no
  credentials, no Referer. A redirect is never followed.

What the response means (owner, 2026-12-01):

- 2xx: done.
- 3xx: not followed; whether it worked is unknown, so the owner confirms it.
- 4xx: the sender refused it; failed.
- 5xx, a timeout or a connection lost after sending began: it may have
  reached the sender; the owner confirms it. Never sent again on its own.
- The name did not resolve, or the connection was not made: nothing was
  sent, so the Executor may try again (at most three attempts).

The response body is never read or stored; the result is the status code.
"""

import http.client
import ipaddress
import socket
import ssl
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from pydantic import SecretStr

from app.extraction.unsubscribe import url_refusal
from app.providers.actions import ActionError, UncertainError

KIND = "unsubscribe"
BODY = b"List-Unsubscribe=One-Click"
HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": "Sinan-Unsubscribe/1",
}
PORT = 443
TIMEOUT = 10.0

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolve = Callable[[str, int], list[str]]
Allowed = Callable[[Address], bool]


def system_resolve(host: str, port: int) -> list[str]:
    """Every address the host resolves to."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def is_public(address: Address) -> bool:
    """A globally routable unicast address. An IPv4 address written as IPv6
    is judged as the IPv4 address it is."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast


def vetted(host: str, port: int, resolve: Resolve, allowed: Allowed) -> str:
    """The address to connect to, once every address of the host passed."""
    try:
        found = resolve(host, port)
    except OSError as exc:
        raise ActionError("dns_error", True) from exc
    if not found:
        raise ActionError("dns_error", True)
    addresses: list[Address] = []
    for text in found:
        # A link-local IPv6 answer may carry a zone, like fe80::1%eth0
        bare = text.split("%")[0]
        try:
            address = ipaddress.ip_address(bare)
        except ValueError as exc:
            raise ActionError("private_address", False) from exc
        if not allowed(address):
            raise ActionError("private_address", False)
        addresses.append(address)
    return str(addresses[0])


class Pinned(http.client.HTTPSConnection):
    """An HTTPS connection to an address checked beforehand. The host name is
    still used for the certificate check (SNI) and the Host header."""

    def __init__(
        self, host: str, address: str, port: int, tls: ssl.SSLContext, timeout: float
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=tls)
        self._address = address
        self._tls = tls

    def connect(self) -> None:
        raw = socket.create_connection((self._address, self.port), self.timeout)
        try:
            self.sock = self._tls.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def path_of(url: str) -> str:
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return path


def outcome(status: int) -> dict[str, Any]:
    """The result for a response status, or the error it means."""
    if 200 <= status < 300:
        return {"status": status}
    if 400 <= status < 500:
        raise ActionError(f"http_{status}", False)
    if 300 <= status < 400:
        raise UncertainError("redirected")
    raise UncertainError(f"http_{status}")


class UnsubscribeSender:
    """The ActionProvider for `unsubscribe`. It needs no Google token; the
    one it is given is ignored. The resolver, the address rule, the TLS
    context and the port are parameters only so tests can use a local
    server; the Executor uses the defaults."""

    def __init__(
        self,
        resolve: Resolve = system_resolve,
        allowed: Allowed = is_public,
        tls: ssl.SSLContext | None = None,
        port: int = PORT,
        timeout: float = TIMEOUT,
    ) -> None:
        self._resolve = resolve
        self._allowed = allowed
        self._tls = tls or ssl.create_default_context()
        self._port = port
        self._timeout = timeout

    def before(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        """Unsubscribe has no undo, so there is nothing to read first."""
        if kind != KIND:
            raise ActionError("wrong_kind", False)
        return {}

    def run(self, kind: str, target: dict[str, Any], token: SecretStr) -> dict[str, Any]:
        if kind != KIND:
            raise ActionError("wrong_kind", False)
        url = str(target.get("url") or "")
        if url_refusal(url) is not None:
            raise ActionError("bad_url", False)
        host = (urlsplit(url).hostname or "").rstrip(".").lower()
        address = vetted(host, self._port, self._resolve, self._allowed)
        conn = Pinned(host, address, self._port, self._tls, self._timeout)
        try:
            status = self._send(conn, path_of(url))
        finally:
            conn.close()
        return outcome(status)

    def _send(self, conn: Pinned, path: str) -> int:
        try:
            conn.connect()
        except ssl.SSLError as exc:
            # Includes a certificate that does not match the host
            raise ActionError("tls_error", False) from exc
        except OSError as exc:
            # Nothing of the request was sent
            raise ActionError("connect_error", True) from exc
        try:
            conn.request("POST", path, body=BODY, headers=HEADERS)
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            raise UncertainError("no_response") from exc
        return resp.status

    def read_back(self, kind: str, target: dict[str, Any], token: SecretStr) -> bool:
        """Nothing can be read back: `run` returned only for a 2xx response
        and raised for everything else."""
        if kind != KIND:
            raise ActionError("wrong_kind", False)
        return True
