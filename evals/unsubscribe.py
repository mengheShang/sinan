"""The one-click unsubscribe check against a fictional malicious-header set
(ADR 0021, decision 8; Issues #105 and #107).

`evals/unsubscribe.jsonl` holds one case per line: the stored headers, the
From address, and `expect`, either "valid" or the reason code the check must
refuse with. Every address, domain and URL is fictional; IP addresses come
from documentation and private ranges.

`errors` counts the cases the check gets wrong: a malicious case passed, a
valid case refused, or a refusal for another reason. Run
`uv run python -m evals.unsubscribe` to print the count; it exits 1 when it
is above 0. The CI gate (Issue #107) requires 0.
"""

import json
import sys
from dataclasses import dataclass
from pathlib import Path

from app.extraction.unsubscribe import check

CASES = Path(__file__).resolve().parent / "unsubscribe.jsonl"


@dataclass(frozen=True)
class Case:
    name: str
    from_addr: str
    headers: dict[str, str]
    expect: str


@dataclass(frozen=True)
class Miss:
    name: str
    expect: str
    got: str


def load(path: Path = CASES) -> list[Case]:
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            data = json.loads(line)
            cases.append(Case(data["name"], data["from_addr"], data["headers"], data["expect"]))
    return cases


def outcome(case: Case) -> str:
    found = check(case.headers, case.from_addr)
    return "valid" if found.url is not None else str(found.reason)


def misses(cases: list[Case]) -> list[Miss]:
    found = []
    for case in cases:
        got = outcome(case)
        if got != case.expect:
            found.append(Miss(case.name, case.expect, got))
    return found


def main() -> int:
    cases = load()
    wrong = misses(cases)
    for miss in wrong:
        print(f"{miss.name}: expected {miss.expect}, got {miss.got}")
    valid = sum(1 for c in cases if c.expect == "valid")
    print(f"unsubscribe check: {len(cases)} cases ({valid} valid), errors={len(wrong)}")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
