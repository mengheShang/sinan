"""CI check: Gmail writes happen only in the Executor's writer (CLAUDE.md rule 4).

Run with `uv run python -m scripts.forbidden_api`; it prints each finding and
exits 1 when there is any. Rules, over the Python files in app/ and apps/:

1. Nowhere: the Google client library's send, delete, trash, draft or
   settings calls.
2. The read-only Gmail client (app/providers/gmail.py, gmail_parse.py):
   no request but GET, and no write endpoint at all.
3. The writer (app/providers/gmail_write.py, Issue #100): POST is allowed,
   but no PUT, PATCH, DELETE or generic request, no send, trash, delete,
   draft, import, insert, settings or batch endpoint, and no request to an
   existing label (no rename, recolor or delete).
4. Everywhere else: no Gmail modify or labels endpoint, and only the
   Executor (apps/executor/) may use the GmailWriter class.

Tests in tests/test_forbidden_api.py run `scan` on small trees to show each
rule fails when broken.
"""

import re
import sys
from pathlib import Path

ROOTS = ("app", "apps")
SKIP = ("apps/web/",)
READ_ONLY = ("app/providers/gmail.py", "app/providers/gmail_parse.py")
WRITER = "app/providers/gmail_write.py"
EXECUTOR = "apps/executor/"

CLIENT = re.compile(
    r"messages\(\)\s*\.\s*(send|delete|trash|batchDelete)|drafts\(\)\s*\.\s*send|\.settings\(\)"
)
REST_WRITE = re.compile(
    r"\.(post|put|patch|delete|request)\(|/(send|trash|untrash|modify|batchDelete|batchModify"
    r"|import|insert|drafts|settings|labels)\b"
)
WRITER_FORBIDDEN = re.compile(
    r"\.(put|patch|delete|request)\(|/(send|trash|untrash|batchDelete|batchModify|import"
    r"|insert|drafts|settings)\b|LABELS_URL\}/|labels/\{"
)
GMAIL_WRITE = re.compile(r"/modify\b|batchModify|users/me/labels")
WRITER_CLASS = re.compile(r"\bGmailWriter\b")


def python_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for top in ROOTS:
        base = root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if not rel.startswith(SKIP):
                found.append(path)
    return found


def findings_in(rel: str, text: str) -> list[str]:
    """The rule each line of one file breaks, as "path:line: reason"."""
    found: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        where = f"{rel}:{number}"
        if CLIENT.search(line):
            found.append(f"{where}: a forbidden Gmail client call")
        if rel in READ_ONLY and REST_WRITE.search(line):
            found.append(f"{where}: a write in the read-only Gmail client")
        if rel == WRITER and WRITER_FORBIDDEN.search(line):
            found.append(f"{where}: a write the Gmail writer may not make")
        outside = rel != WRITER and rel not in READ_ONLY
        if outside and GMAIL_WRITE.search(line):
            found.append(f"{where}: a Gmail write endpoint outside the writer")
        allowed = rel == WRITER or rel.startswith(EXECUTOR)
        if not allowed and WRITER_CLASS.search(line):
            found.append(f"{where}: the Gmail writer used outside the Executor")
    return found


def scan(root: Path) -> list[str]:
    findings: list[str] = []
    for path in python_files(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        findings.extend(findings_in(rel, text))
    return findings


def main() -> int:
    findings = scan(Path.cwd())
    for line in findings:
        print(line)
    if findings:
        print("Forbidden Gmail API use found (CLAUDE.md rule 4)")
        return 1
    print("No forbidden Gmail API use")
    return 0


if __name__ == "__main__":
    sys.exit(main())
