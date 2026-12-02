"""The CI forbidden-API check (scripts/forbidden_api.py; CLAUDE.md rule 4).

Each rule is shown to fail on a small tree that breaks it.
"""

from pathlib import Path

import pytest

from scripts.forbidden_api import scan

REPO = Path(__file__).resolve().parent.parent


def tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def test_the_repository_passes() -> None:
    assert scan(REPO) == []


CLEAN = {
    "app/providers/gmail.py": 'URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"\n'
    "resp = self._http.get(URL)\n",
    "app/providers/gmail_write.py": 'resp = self._http.post(f"{MESSAGES_URL}/{gid}/modify")\n'
    'LABELS = "https://gmail.googleapis.com/gmail/v1/users/me/labels"\n',
    "apps/executor/main.py": "writer = Routed(GmailWriter(), other=UnsubscribeSender())\n",
    "app/providers/unsubscribe_send.py": "class UnsubscribeSender:\n",
    "app/db/labels.py": '"""See app/db/labels.py."""\n',
}


def test_a_clean_tree_passes(tmp_path: Path) -> None:
    assert scan(tree(tmp_path, CLEAN)) == []


@pytest.mark.parametrize(
    ("rel", "line", "reason"),
    [
        # Rule 4: a Gmail write outside the writer
        ("app/db/sync.py", 'url = f"{BASE}/messages/{gid}/modify"', "outside the writer"),
        ("apps/worker/job.py", 'client.post(".../messages/batchModify")', "outside the writer"),
        (
            "apps/api/x.py",
            'URL = "https://gmail.googleapis.com/gmail/v1/users/me/labels"',
            "outside",
        ),
        (
            "apps/api/x.py",
            "from app.providers.gmail_write import GmailWriter",
            "outside the Executor",
        ),
        ("apps/worker/x.py", "w = GmailWriter()", "outside the Executor"),
        ("apps/api/x.py", "s = UnsubscribeSender()", "outside the Executor"),
        # Rule 2: the read-only client
        ("app/providers/gmail.py", "self._http.post(URL)", "read-only"),
        ("app/providers/gmail.py", 'URL = f"{BASE}/messages/{gid}/modify"', "read-only"),
        # Rule 3: the writer's own limits
        ("app/providers/gmail_write.py", "self._http.delete(url)", "may not make"),
        ("app/providers/gmail_write.py", "self._http.patch(url)", "may not make"),
        ("app/providers/gmail_write.py", 'url = f"{MESSAGES_URL}/{gid}/trash"', "may not make"),
        ("app/providers/gmail_write.py", 'url = f"{BASE}/messages/send"', "may not make"),
        ("app/providers/gmail_write.py", 'url = f"{LABELS_URL}/{label_id}"', "may not make"),
        ("app/providers/gmail_write.py", 'url = f"{BASE}/settings/filters"', "may not make"),
        # Rule 1: the client library, anywhere
        ("app/anything.py", "service.users().messages().send(body=b)", "client call"),
        ("app/anything.py", "service.users().settings().filters()", "client call"),
    ],
)
def test_each_rule_fails_when_broken(tmp_path: Path, rel: str, line: str, reason: str) -> None:
    files = {**CLEAN, rel: CLEAN.get(rel, "") + line + "\n"}
    findings = scan(tree(tmp_path, files))
    assert findings, f"{rel} should be refused"
    assert any(reason in f and f.startswith(rel) for f in findings)


def test_the_web_app_is_not_scanned(tmp_path: Path) -> None:
    files = {**CLEAN, "apps/web/x.py": 'URL = "/messages/abc/modify"\n'}
    assert scan(tree(tmp_path, files)) == []


@pytest.mark.parametrize(
    "line",
    [
        "from app.actions.grants import create, pause_over_cap",
        "from app.actions.grants import resume",
        "grants.revoke(session, gid, now)",
        "session.add(Grant(account_id=a))",
        "session.execute(update(Grant).values(paused_at=None))",
        "grant.revoked_at = now",
        "grant.senders = ['x@y.org']",
        "grant.paused_at = None",
    ],
)
def test_worker_code_may_only_pause_over_cap(tmp_path: Path, line: str) -> None:
    files = {**CLEAN, "apps/worker/grant_job.py": line + "\n"}
    findings = scan(tree(tmp_path, files))
    assert any("beyond pause_over_cap" in f for f in findings)


def test_worker_code_may_pause_over_cap(tmp_path: Path) -> None:
    lines = "from app.actions.grants import pause_over_cap\npause_over_cap(s, g, now, 3)\n"
    files = {**CLEAN, "app/actions/grant_queue.py": lines}
    assert scan(tree(tmp_path, files)) == []
