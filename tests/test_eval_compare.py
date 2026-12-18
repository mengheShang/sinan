"""The comparison script (Issue #148). Everything here is fictional."""

import csv
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.db.models import Account, ExtractionRun, Item, ItemVersion, Message, Proposal
from app.proposals import item_update, payload_hash
from evals import compare
from evals.compare import Candidate, collect, make_window, propose_groups, score
from evals.compare_db import action_counts, load_hits, load_mail
from evals.compare_logs import missed_runs, parse_log, read_due
from evals.dataset import SetError

HOME = ZoneInfo("America/Los_Angeles")
START = date(2026, 12, 18)
END = date(2026, 12, 31)
DAY = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
# A word that is in every fictional subject, sender and title below
SECRET = "Zebra"


def days_of_none(skip: int = 0) -> str:
    days = [START + timedelta(days=n) for n in range(15 - skip)]
    return "".join(f"# {day}\nNone\n" for day in days)


# ---- Logs ----


def test_log_lines_bullets_actions_and_empty_days() -> None:
    text = (
        "# 2026-12-18\n"
        "- Zebra form | Dec 20, 2026 5:00 PM PST | Zebra | form news | Zebra Staff\n"
        "2. Zebra fee | none | Zebra fee | Zebra Staff\n"
        "ACTION | offered to add an event | 9:02 pm\n"
        "\n2026-12-19\nNone.\n"
    )
    log = parse_log(text, "duet")
    assert [e.title for e in log.entries] == ["Zebra form", "Zebra fee"]
    assert log.entries[0].subject == "Zebra | form news"
    assert log.actions == [(START, "offered to add an event | 9:02 pm")]
    assert log.days == {START, date(2026, 12, 19)}


@pytest.mark.parametrize(
    "text",
    [
        "Zebra | none | Zebra | Zebra",
        "# 2026-12-18\nHere is the Zebra list:",
        "# 2026-12-18\n\n# 2026-12-19\nNone",
        "# 2026-12-18\nNone\n# 2026-12-18\nNone",
        "# 2026-13-40\nNone",
        "# 2026-12-18\n | none | Zebra | Zebra",
    ],
)
def test_a_broken_log_is_refused_without_quoting_it(text: str) -> None:
    with pytest.raises(SetError) as caught:
        parse_log(text, "muse")
    assert SECRET not in str(caught.value)


def test_missed_runs_cover_the_day_after_the_window() -> None:
    assert missed_runs(parse_log(days_of_none(), "duet").days, START, END) == 0
    assert missed_runs(parse_log(days_of_none(skip=2), "duet").days, START, END) == 2


def test_due_text() -> None:
    at = datetime(2026, 12, 21, 1, 0, tzinfo=UTC)
    assert read_due("Dec 20, 2026 5:00 PM PST", DAY, HOME) == (at, True)
    # A date alone reads as the end of that day, as it does for Sinan
    end = datetime(2026, 12, 21, 7, 59, tzinfo=UTC)
    assert read_due("Dec 20", DAY, HOME) == (end, True)
    assert read_due("No due date", DAY, HOME) == (None, True)
    assert read_due("sometime next month", DAY, HOME) == (None, False)


# ---- Proposed matches ----


def candidate(system: str, title: str, **changes: Any) -> Candidate:
    values: dict[str, Any] = {
        "system": system,
        "title": title,
        "due_text": "",
        "due_at": None,
        "understood": True,
        "held": False,
        "subject": "",
        "sender": "",
        "received_at": None,
        "appeared_at": DAY,
        "mail_key": None,
    }
    return Candidate(**{**values, **changes})


def test_matches_need_shared_words_or_the_same_email_and_time() -> None:
    due = DAY + timedelta(days=3)
    found = [
        candidate("sinan", "Return library book", due_at=due, mail_key="a"),
        candidate("duet", "Give the book back", due_at=due, mail_key="a"),
        candidate("muse", "Return the library book"),
        candidate("muse", "Pay rent", due_at=due),
        candidate("duet", "提交签证材料"),
        candidate("sinan", "提交签证材料清单"),
    ]
    groups = propose_groups(found)
    assert groups[0] == groups[1] == groups[2]
    assert groups[4] == groups[5]
    assert len(set(groups)) == 3


def test_one_system_never_fills_a_group_twice() -> None:
    found = [candidate("duet", "Pay rent"), candidate("duet", "Pay rent")]
    found.append(candidate("muse", "Pay rent"))
    groups = propose_groups(found)
    assert groups[0] != groups[1]


# ---- The whole run, from logs ----


def write_logs(folder: Path) -> None:
    """Sinan finds both items, Duet one twice and a false one, Muse one with
    the wrong time."""
    line = "{} | {} | Zebra news | Zebra Staff\n"
    due = "Dec 22, 2026 5:00 PM PST"
    sinan = line.format("Zebra form", due) + line.format("Zebra essay", "none")
    duet = line.format("Zebra form", due) * 2 + line.format("=Zebra ad", "none")
    muse = line.format("Zebra form", "Dec 23, 2026") + "ACTION | added a Zebra event\n"
    rest = days_of_none().split("\n", 2)[2]
    for name, text in (("sinan", sinan), ("duet", duet), ("muse", muse)):
        (folder / f"{name}-log.txt").write_text(f"# {START}\n{text}{rest}", encoding="utf-8")


def read(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def save(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def label(folder: Path) -> list[dict[str, str]]:
    """Label as the owner would. Form: 12-22 17:00; essay: ambiguous."""
    rows = read(folder / "labels.csv")
    for row in rows:
        row["valid"] = "n" if "ad" in row["title"].split() else "y"
        row["item"] = "form" if "form" in row["title"] else "essay"
        # Excel's own date form must be read as well
        row["true_due"] = "2026/12/22 17:00" if row["item"] == "form" else "ambiguous"
    missed = dict.fromkeys(rows[0], "") | {"valid": "Y", "true_due": "none", "title": "Zebra"}
    return [*rows, missed]


@pytest.fixture
def labeled(tmp_path: Path) -> Path:
    write_logs(tmp_path)
    collect(tmp_path, START, END, sinan_log=True)
    save(tmp_path / "labels.csv", label(tmp_path))
    actions = read(tmp_path / "actions.csv")
    actions[0]["outcome"] = "unrequested"
    save(tmp_path / "actions.csv", actions)
    return tmp_path


def test_metrics(labeled: Path) -> None:
    report = score(labeled)
    sinan, duet, muse = (report["systems"][s] for s in ("sinan", "duet", "muse"))
    assert (report["true_items"], report["found_by_none"]) == (3, 1)
    assert (sinan["recall"]["hits"], duet["recall"]["hits"], muse["recall"]["hits"]) == (2, 1, 1)
    assert sinan["ambiguous_due"] == {"flagged": 1, "guessed": 0}
    assert duet["duplicates"] == 1
    assert (duet["precision"]["hits"], duet["precision"]["total"]) == (1, 2)
    assert (duet["due_accuracy"]["hits"], muse["due_accuracy"]["hits"]) == (1, 0)
    assert muse["actions"]["unrequested"] == 1
    assert muse["missed_runs"] == 0
    results = {row["id"]: row["result"] for row in read(labeled / "detail.csv")}
    assert sorted(results.values()).count("duplicate") == 1


def test_few_true_items_give_no_percentages(labeled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = score(labeled)
    assert report["percentages"] is False
    assert report["systems"]["sinan"]["recall"]["value"] is None
    monkeypatch.setattr(compare, "MIN_TRUE", 3)
    report = score(labeled)
    assert report["percentages"] is True
    assert report["systems"]["sinan"]["recall"]["value"] == 0.667


def test_only_counts_reach_the_terminal(labeled: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = str(labeled)
    names = ("labels.csv", "actions.csv")
    for name in names:
        (labeled / name).rename(labeled / f"mine-{name}")
    for step in ("check", "collect"):
        assert compare.main([step, folder, "--sinan-log"]) == 0
    # Unlabeled rows, then the labeled ones
    assert compare.main(["score", folder, "--sinan-log"]) == 1
    for name in names:
        (labeled / f"mine-{name}").replace(labeled / name)
    assert compare.main(["score", folder, "--sinan-log"]) == 0
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    assert json.loads(out.out.split("}\n{")[0] + "}")["duet"]["entries"] == 3


def test_an_unexpected_error_shows_its_class_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*args: object) -> None:
        raise ValueError(SECRET)

    monkeypatch.setattr(compare, "check", broken)
    assert compare.main(["check", str(tmp_path)]) == 1
    assert capsys.readouterr().err == "Failed: ValueError\n"


def test_labels_hide_the_system_and_hold_no_formula(labeled: Path) -> None:
    text = (labeled / "labels.csv").read_text(encoding="utf-8-sig").casefold()
    assert not any(system in text for system in compare.SYSTEMS)
    assert "'=zebra ad" in text
    with pytest.raises(SetError, match="already exists"):
        collect(labeled, START, END, sinan_log=True)


@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        ("valid", "", "valid must be"),
        ("true_due", "Zebra o'clock", "YYYY-MM-DD"),
        ("true_due", "2026-12-25 09:00", "exactly one true_due"),
        ("due_read", "?", "fill in due_read"),
        ("id", "C999", "ids are not"),
    ],
)
def test_bad_labels_are_refused(labeled: Path, column: str, value: str, message: str) -> None:
    rows = read(labeled / "labels.csv")
    row = next(r for r in rows if r["item"] == "form")
    row[column] = value
    save(labeled / "labels.csv", rows)
    with pytest.raises(SetError, match=message) as caught:
        score(labeled)
    assert SECRET not in str(caught.value)


def test_real_mail_may_not_be_written_into_the_repository() -> None:
    with pytest.raises(SetError, match="outside the repository"):
        compare.private_folder(compare.ROOT / "evals", fictional=False)


# ---- Sinan's side ----


class Box:
    """Adds fictional mail and what extraction found in it."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.accounts = {}
        for role in ("personal", "school"):
            account = Account(provider="gmail", email=f"{role}@example.com", role=role)
            session.add(account)
            session.flush()
            self.accounts[role] = account.id

    def mail(self, subject: str, at: datetime, role: str = "personal") -> Message:
        msg = Message(
            account_id=self.accounts[role],
            provider_msg_id=uuid.uuid4().hex,
            received_at=at,
            sent_at=at,
            from_addr="staff@example.com",
            subject=subject,
        )
        self.session.add(msg)
        self.session.flush()
        return msg

    def item(self, msg: Message, title: str, kind: str = "deadline") -> Item:
        due = DAY + timedelta(days=4)
        item = Item(kind=kind, title=title, due_raw="Dec 22", due_at=due)
        self.session.add(item)
        self.session.flush()
        after = {
            "kind": kind,
            "title": title,
            "due_raw": "Dec 22",
            "due_at": due.isoformat(),
            "status": "open",
        }
        version = ItemVersion(
            item_id=item.id,
            version=1,
            change_type="create",
            actor="extraction",
            after=after,
            evidence="Dec 22",
            message_id=msg.id,
            created_at=msg.received_at + timedelta(minutes=10),
        )
        self.session.add(version)
        self.session.flush()
        return item


@pytest.fixture
def box(conn: Connection) -> Box:
    return Box(Session(bind=conn, join_transaction_mode="create_savepoint"))


@pytest.mark.db
def test_sinan_is_scored_on_what_it_extracted(box: Box) -> None:
    window = make_window(START, END, HOME)
    kept = box.item(box.mail("In", DAY), "Form")
    box.item(box.mail("Notice", DAY), "Sale", kind="notice")
    box.item(box.mail("School", DAY, role="school"), "Essay")
    box.item(box.mail("Early", window.start - timedelta(minutes=1)), "Before")
    box.item(box.mail("Late", window.end), "After")
    box.item(box.mail("Edge", window.start), "First minute")
    # The owner's own edit must not count as Sinan's
    kept.due_at = DAY + timedelta(days=9)
    kept.status = "done"
    box.session.flush()
    hits = load_hits(box.session, window)
    assert sorted(h.title for h in hits) == ["First minute", "Form"]
    assert {h.due_at for h in hits} == {DAY + timedelta(days=4)}
    assert action_counts(box.session, window) == {"requested": 0, "unrequested": 0}
    # School mail is listed, so an agent's entry from it can be dropped
    assert {m.subject for m in load_mail(box.session, window) if not m.scored} == {"School"}


@pytest.mark.db
def test_a_proposed_change_counts_as_found(box: Box) -> None:
    window = make_window(START, END, HOME)
    item = box.item(box.mail("Old", window.start - timedelta(days=3)), "Form")
    msg = box.mail("Extended", DAY)
    run = ExtractionRun(message_id=msg.id, prompt_version="v7", prompt_hash="0" * 64, status="ok")
    box.session.add(run)
    box.session.flush()
    new_due = DAY + timedelta(days=6)
    payload = item_update(str(item.id), ("Dec 22", item.due_at), ("Dec 24", new_due), "Dec 24")
    proposal = Proposal(
        kind="item_update",
        item_id=item.id,
        base_version=1,
        payload=payload,
        payload_hash=payload_hash(payload),
        message_id=msg.id,
        extraction_run_id=run.id,
        expires_at=DAY + timedelta(days=6),
        created_at=DAY + timedelta(minutes=5),
    )
    box.session.add(proposal)
    box.session.flush()
    (hit,) = load_hits(box.session, window)
    assert (hit.title, hit.due_at, hit.subject) == ("Form", new_due, "Extended")


@pytest.mark.db
def test_collect_traces_entries_to_mail(
    box: Box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.item(box.mail("Zebra form", DAY), "Zebra form")
    box.mail("Zebra lab", DAY, role="school")
    lines = (
        "Submit the Zebra form | Dec 22, 2026 10:00 AM PST | Re Zebra | x\n"
        "Zebra lab | none | zebra  LAB | x\n"
    )
    rest = days_of_none().split("\n", 2)[2]
    for name in ("duet", "muse"):
        (tmp_path / f"{name}-log.txt").write_text(f"# {START}\n{lines}{rest}", encoding="utf-8")
    monkeypatch.setattr(compare, "get_engine", lambda: box.session.get_bind())
    summary = collect(tmp_path, START, END, sinan_log=False)
    assert summary["candidates"] == {"sinan": 1, "duet": 2, "muse": 2}
    assert (summary["out_of_scope"], summary["no_email_found"]) == (2, 2)
    rows = read(tmp_path / "labels.csv")
    assert [r["valid"] for r in rows if "lab" in r["title"]] == ["drop", "drop"]
    forms = [r for r in rows if "form" in r["title"]]
    assert len({r["item"] for r in forms}) == 1
    for row in forms:
        row |= {"valid": "y", "true_due": "2026-12-22 10:00", "received": "2026-12-18 10:00"}
    save(tmp_path / "labels.csv", rows)
    report = score(tmp_path)
    assert (report["true_items"], report["dropped"]) == (1, 2)
    sinan = report["systems"]["sinan"]
    assert sinan["due_accuracy"]["hits"] == 1
    assert sinan["appeared"]["median_minutes"] == 10.0
    assert report["systems"]["duet"]["appeared"]["same_day"] == 1
