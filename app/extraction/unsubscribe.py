"""Does an email offer a valid one-click unsubscribe? (ADR 0021, decision 8;
Issue #105). Pure: no network and no database.

An email passes only when all of these hold:

1. It has `List-Unsubscribe` and `List-Unsubscribe-Post` whose value is
   exactly `List-Unsubscribe=One-Click` (RFC 8058).
2. `List-Unsubscribe` offers an HTTPS URL, and it is a plain one: no user
   info, a host name (not an IP address, `localhost` or an internal name),
   no port but 443, no whitespace or control characters, at most 2048
   characters. `mailto:` alone is not enough; plain HTTP is refused.
3. Gmail's own `Authentication-Results` (ADR 0010) shows `dkim=pass` for a
   domain aligned with the From domain (the same domain or a parent of it),
   and DMARC did not fail.
4. A `DKIM-Signature` with that `d=` lists both `List-Unsubscribe` and
   `List-Unsubscribe-Post` in its `h=`: the sender signed them, so they were
   not added on the way.

Sinan does not verify DKIM signatures itself; it trusts Gmail's result and
checks coverage. Whether the host resolves only to public addresses is
checked when the request is sent (Issue #106), since DNS can change.

The result is a reason code when refused, never header content.
"""

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from email.utils import parseaddr
from urllib.parse import urlsplit

from app.extraction.prefilter import domain_matches, domain_of
from app.extraction.trust import checked_domain, gmail_checks

ONE_CLICK = "list-unsubscribe=one-click"
MAX_URL = 2048
URI = re.compile(r"<([^<>]*)>")
INTERNAL = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".intranet")
CONTROL = re.compile(r"[\x00-\x20\x7f]")


@dataclass(frozen=True)
class Unsubscribe:
    """Exactly one of `url` and `reason` is set."""

    url: str | None
    reason: str | None
    # The signing domain the check relied on, for display and audit
    domain: str | None = None


def refused(reason: str) -> Unsubscribe:
    return Unsubscribe(None, reason)


def header(headers: Mapping[str, str], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


def signatures(headers: Mapping[str, str]) -> list[str]:
    """Every stored DKIM-Signature: "DKIM-Signature", "DKIM-Signature-2", ..."""
    found = []
    for key, value in headers.items():
        lower = key.lower()
        if lower == "dkim-signature" or re.fullmatch(r"dkim-signature-\d+", lower):
            found.append(value)
    return found


def tags(signature: str) -> dict[str, str]:
    """A DKIM-Signature's tags, lowercased names, whitespace removed."""
    out: dict[str, str] = {}
    for part in signature.split(";"):
        name, sep, value = part.partition("=")
        if sep:
            out[name.strip().lower()] = "".join(value.split())
    return out


def https_url(value: str) -> str | Unsubscribe:
    """The first HTTPS URL in List-Unsubscribe, or why there is none."""
    uris = [str(u).strip() for u in URI.findall(value)]
    if not uris:
        return refused("no_url")
    for uri in uris:
        if uri.lower().startswith("https://"):
            return uri
    if any(u.lower().startswith("http://") for u in uris):
        return refused("not_https")
    return refused("no_https_url")


def is_internal(host: str) -> bool:
    if host == "localhost" or "." not in host:
        return True
    return host.endswith(INTERNAL)


def url_refusal(url: str) -> str | None:
    if len(url) > MAX_URL or CONTROL.search(url):
        return "bad_url"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "bad_url"
    if parts.scheme != "https":
        return "not_https"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "user_info"
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        return "bad_url"
    try:
        ipaddress.ip_address(host)
        return "ip_host"
    except ValueError:
        pass
    if is_internal(host):
        return "private_host"
    if port is not None and port != 443:
        return "bad_port"
    return None


def aligned_dkim(headers: Mapping[str, str], from_domain: str) -> str | Unsubscribe:
    """The domain of a Gmail-verified DKIM pass aligned with From."""
    checks = gmail_checks(headers)
    if checks is None:
        return refused("no_auth")
    if any(c.method == "dmarc" and c.result == "fail" for c in checks):
        return refused("dmarc_failed")
    for check in checks:
        if check.method != "dkim":
            continue
        signed = checked_domain(check)
        if signed is None:
            continue
        domain = signed.lower()
        if domain_matches(from_domain, frozenset({domain})):
            return domain
    return refused("dkim_not_aligned")


def signs_both(headers: Mapping[str, str], domain: str) -> bool:
    """A DKIM-Signature from `domain` covers both unsubscribe headers."""
    for signature in signatures(headers):
        found = tags(signature)
        if found.get("d", "").lower() != domain:
            continue
        signed = {h.strip().lower() for h in found.get("h", "").split(":")}
        if {"list-unsubscribe", "list-unsubscribe-post"} <= signed:
            return True
    return False


def check(headers: Mapping[str, str], from_addr: str | None) -> Unsubscribe:
    """Whether the email offers a valid one-click unsubscribe, and its URL."""
    listed = header(headers, "List-Unsubscribe")
    if listed is None:
        return refused("no_list_unsubscribe")
    post = header(headers, "List-Unsubscribe-Post")
    if post is None or post.strip().lower() != ONE_CLICK:
        return refused("no_one_click")
    url = https_url(listed)
    if isinstance(url, Unsubscribe):
        return url
    reason = url_refusal(url)
    if reason is not None:
        return refused(reason)
    sender = parseaddr(from_addr or "")[1].lower()
    from_domain = domain_of(sender)
    if from_domain is None:
        return refused("no_sender")
    domain = aligned_dkim(headers, from_domain)
    if isinstance(domain, Unsubscribe):
        return domain
    if not signs_both(headers, domain):
        return refused("headers_not_signed")
    return Unsubscribe(url, None, domain)
