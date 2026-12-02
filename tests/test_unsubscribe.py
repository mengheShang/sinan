"""The one-click unsubscribe check (ADR 0021, decision 8; Issue #105).

Fictional headers only. The full malicious set is evals/unsubscribe.jsonl.
"""

import pytest

from app.extraction.unsubscribe import check, tags, url_refusal
from app.providers.gmail_parse import header_map
from evals.unsubscribe import Case, load, misses, outcome

CASES = load()


def test_the_set_has_both_kinds() -> None:
    expects = [c.expect for c in CASES]
    assert expects.count("valid") >= 5
    assert len(expects) - expects.count("valid") >= 30


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_each_case(case: Case) -> None:
    assert outcome(case) == case.expect


def test_the_error_count_is_zero() -> None:
    assert misses(CASES) == []


def test_a_valid_case_gives_its_url_and_domain() -> None:
    (basic,) = [c for c in CASES if c.name == "valid_basic"]
    found = check(basic.headers, basic.from_addr)
    assert found.url == "https://lists.example.org/unsub/abc123"
    assert found.domain == "lists.example.org"
    assert found.reason is None


def test_refusals_hold_no_header_content() -> None:
    for case in CASES:
        found = check(case.headers, case.from_addr)
        if found.reason is not None:
            assert found.url is None
            assert "example" not in found.reason


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://lists.example.org/u", None),
        ("https://lists.example.org:443/u", None),
        ("https://LISTS.EXAMPLE.ORG./u", None),
        ("https://10.0.0.1/u", "ip_host"),
        ("https://[fe80::1]/u", "ip_host"),
        ("https://a.b.localhost/u", "private_host"),
        ("https://lists.example.org:80/u", "bad_port"),
        ("https://lists.example.org:99999/u", "bad_url"),
        ("ftp://lists.example.org/u", "not_https"),
    ],
)
def test_url_rules(url: str, reason: str | None) -> None:
    assert url_refusal(url) == reason


def test_signature_tags() -> None:
    found = tags(
        "v=1; d=Lists.Example.org; h=From:\n  List-Unsubscribe : List-Unsubscribe-Post; b=x"
    )
    assert found["d"] == "Lists.Example.org"
    assert found["h"] == "From:List-Unsubscribe:List-Unsubscribe-Post"


def test_sync_keeps_the_post_header_and_every_signature() -> None:
    payload = {
        "headers": [
            {"name": "From", "value": "Lists <news@lists.example.org>"},
            {"name": "List-Unsubscribe-Post", "value": "List-Unsubscribe=One-Click"},
            {"name": "DKIM-Signature", "value": "v=1; d=esp.example.net; h=from"},
            {"name": "DKIM-Signature", "value": "v=1; d=lists.example.org; h=from"},
            {"name": "X-Tracking", "value": "dropped"},
        ]
        + [{"name": "DKIM-Signature", "value": f"v=1; d=extra{n}.example.org"} for n in range(6)]
    }
    found = header_map(payload)
    assert found["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert found["DKIM-Signature"].startswith("v=1; d=esp.example.net")
    assert found["DKIM-Signature-2"].startswith("v=1; d=lists.example.org")
    # At most five signatures are kept
    assert "DKIM-Signature-5" in found and "DKIM-Signature-6" not in found
    assert "X-Tracking" not in found
