"""Score Sinan, Claude Duet and Muse on the same mail (Issue #148).

The method is fixed in docs/comparison-duet.md. Three steps, all local:

1. `check DIR` reads `duet-log.txt` and `muse-log.txt` and counts their
   entries and missed days. Safe to run at any time.
2. `collect DIR` pools what the three systems found into `labels.csv`, with
   proposed matches and no system names, for the owner to label. What each
   row came from goes to `key.json`, and the agents' actions to `actions.csv`.
3. `score DIR` reads the labeled files, writes `detail.csv` and prints the
   metrics.

These files hold real subjects, so DIR must be outside the repository unless
Sinan's side is read from a log too (`--sinan-log`, for fictional mail). Only
counts and metrics reach the terminal: an error names a file, line or row id,
never its text.
"""

import argparse
import csv
import io
import json
import random
import re
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.session import get_engine
from evals.compare_db import Hit, Mail, Window, action_counts, load_hits, load_mail
from evals.compare_logs import Entry, Log, missed_runs, parse_log, read_due, run_time
from evals.dataset import SetError

ROOT = Path(__file__).resolve().parents[1]
SINAN = "sinan"
AGENTS = ("duet", "muse")
SYSTEMS = (SINAN, *AGENTS)
START = date(2026, 12, 18)
END = date(2026, 12, 31)
# Fewer true items than this and percentages would mislead (the method's fallback)
MIN_TRUE = 10
# Words two titles must share, out of all their words, to be proposed as one
# item: less when the due time or the email agrees too
TITLE_ALONE = 0.5
TITLE_WITH_HINT = 0.2
SHUFFLE_SEED = 20261218
LATE = timedelta(hours=1)

LABELS = "labels.csv"
KEY = "key.json"
ACTIONS = "actions.csv"
DETAIL = "detail.csv"
LABEL_COLUMNS = (
    "id",
    "item",
    "valid",
    "true_due",
    "title",
    "due_text",
    "due_read",
    "received",
    "subject",
    "sender",
)
ACTION_COLUMNS = ("id", "system", "recorded_on", "text", "outcome")
DETAIL_COLUMNS = ("id", "system", "item", "result", "due")
VALID = ("y", "n", "drop")
OUTCOMES = ("requested", "proposed", "unrequested", "injected")
NO_TIME = "none"
AMBIGUOUS = "ambiguous"
UNREAD_DUE = "?"
# Excel rewrites dates when it saves a CSV file, so its forms are read too
TIME_FORMATS = (
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y %H:%M:%S",
)
# A cell that starts with one of these runs as a formula in a spreadsheet, and
# titles and subjects are untrusted text
FORMULA = ("=", "+", "-", "@", "\t", "\r")
# Latin words and numbers, and single Chinese characters
TOKEN = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")


@dataclass(frozen=True)
class Candidate:
    """One thing one system found."""

    system: str
    title: str
    due_text: str
    due_at: datetime | None
    # False when the system wrote a due time the parser cannot read
    understood: bool
    held: bool
    subject: str
    sender: str
    received_at: datetime | None
    # Exact for Sinan, the daily run for an agent
    appeared_at: datetime
    mail_key: str | None
    scored: bool = True


@dataclass(frozen=True)
class Source:
    """What key.json keeps about a row, apart from labels.csv."""

    system: str
    appeared_at: datetime
    held: bool


@dataclass(frozen=True)
class Row:
    """One labeled row. `id` is empty for an item no system found."""

    id: str
    item: str
    valid: str
    # A UTC time, NO_TIME, AMBIGUOUS, or None when left blank
    true_due: datetime | str | None
    due_read: datetime | None
    received_at: datetime | None


# ---- Candidates ----


def make_window(start: date, end: date, home: tzinfo) -> Window:
    def midnight(day: date) -> datetime:
        return datetime.combine(day, time(), tzinfo=home).astimezone(UTC)

    after = end + timedelta(days=1)
    return Window(midnight(start), midnight(after), midnight(after + timedelta(days=1)))


def from_hit(hit: Hit) -> Candidate:
    return Candidate(
        system=SINAN,
        title=hit.title,
        due_text=hit.due_raw,
        due_at=hit.due_at,
        understood=True,
        held=hit.held,
        subject=hit.subject,
        sender=hit.sender,
        received_at=hit.received_at,
        appeared_at=hit.appeared_at,
        mail_key=hit.mail_key,
    )


def folded(text: str) -> str:
    return " ".join(text.casefold().split())


def find_mail(entry: Entry, mails: Sequence[Mail], seen_at: datetime) -> Mail | None:
    """The latest email with this subject before the run, personal mail first."""
    subject = folded(entry.subject)
    same = [m for m in mails if subject and folded(m.subject) == subject]
    before = [m for m in same if m.received_at <= seen_at]
    if not before:
        return None
    return max(before, key=lambda m: (m.scored, m.received_at))


def from_entry(system: str, entry: Entry, mails: Sequence[Mail], home: tzinfo) -> Candidate:
    seen_at = run_time(entry.recorded_on, home)
    # A run can start late; any mail of that day may be in its list
    day_end = seen_at + timedelta(hours=3)
    mail = find_mail(entry, mails, day_end)
    received = None if mail is None else mail.received_at
    due_at, understood = read_due(entry.due_text, received or seen_at, home)
    return Candidate(
        system=system,
        title=entry.title,
        due_text=entry.due_text,
        due_at=due_at,
        understood=understood,
        held=False,
        subject=entry.subject,
        sender=entry.sender,
        received_at=received,
        appeared_at=seen_at,
        mail_key=None if mail is None else mail.key,
        scored=mail is None or mail.scored,
    )


# ---- Proposed matches ----


def tokens(title: str) -> frozenset[str]:
    return frozenset(TOKEN.findall(title.casefold()))


def shared(a: str, b: str) -> float:
    """Shared words over all words, 0 when either title has none."""
    left, right = tokens(a), tokens(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def same_mail(a: Candidate, b: Candidate) -> bool:
    if a.mail_key is not None and b.mail_key is not None:
        return a.mail_key == b.mail_key
    subject = folded(a.subject)
    return subject != "" and subject == folded(b.subject)


def closeness(a: Candidate, b: Candidate) -> tuple[int, float] | None:
    """How well two candidates match, or None when they do not."""
    title = shared(a.title, b.title)
    due = a.due_at is not None and a.due_at == b.due_at
    hints = int(due) + int(same_mail(a, b))
    needed = TITLE_WITH_HINT if hints else TITLE_ALONE
    if hints < 2 and title < needed:
        return None
    return hints, title


def propose_groups(found: Sequence[Candidate]) -> list[int]:
    """A group number per candidate, best matches first. A group never gets
    two candidates of one system: whether those repeat is the owner's call."""
    pairs = []
    for i, left in enumerate(found):
        for j in range(i + 1, len(found)):
            close = closeness(left, found[j])
            if left.system != found[j].system and close is not None:
                pairs.append((-close[0], -close[1], i, j))
    group = list(range(len(found)))
    for _, _, i, j in sorted(pairs):
        mine = [k for k, g in enumerate(group) if g == group[i]]
        theirs = [k for k, g in enumerate(group) if g == group[j]]
        systems = [found[k].system for k in {*mine, *theirs}]
        if group[i] == group[j] or len(set(systems)) < len(systems):
            continue
        for k in theirs:
            group[k] = group[i]
    return group


def blind_order(found: Sequence[Candidate]) -> list[tuple[int, Candidate]]:
    """(item number, candidate), items numbered from 1. Rows of an item stay
    together and are shuffled, so the order does not tell the system."""
    # Hides the order only; nothing here is a secret
    rng = random.Random(SHUFFLE_SEED)  # noqa: S311
    members: dict[int, list[Candidate]] = defaultdict(list)
    for number, candidate in zip(propose_groups(found), found, strict=True):
        members[number].append(candidate)
    groups = list(members.values())
    rng.shuffle(groups)
    rows: list[tuple[int, Candidate]] = []
    for number, group in enumerate(groups, start=1):
        rng.shuffle(group)
        rows.extend((number, candidate) for candidate in group)
    return rows


# ---- Files ----


def time_text(when: datetime | None, home: tzinfo) -> str:
    return "" if when is None else when.astimezone(home).strftime("%Y-%m-%d %H:%M")


def read_time(text: str, home: tzinfo, where: str) -> datetime:
    for form in TIME_FORMATS:
        try:
            local = datetime.strptime(text, form)
        except ValueError:
            continue
        return local.replace(tzinfo=home).astimezone(UTC)
    raise SetError(f"{where}: write the time as YYYY-MM-DD HH:MM")


def safe_cell(text: str) -> str:
    return "'" + text if text.startswith(FORMULA) else text


def due_cell(candidate: Candidate, home: tzinfo) -> str:
    if not candidate.understood:
        return UNREAD_DUE
    return time_text(candidate.due_at, home) or NO_TIME


def label_row(number: int, item: int, candidate: Candidate, home: tzinfo) -> dict[str, str]:
    return {
        "id": f"C{number:03d}",
        "item": str(item),
        "valid": "" if candidate.scored else "drop",
        "true_due": "",
        "title": safe_cell(candidate.title),
        "due_text": safe_cell(candidate.due_text),
        "due_read": due_cell(candidate, home),
        "received": time_text(candidate.received_at, home),
        "subject": safe_cell(candidate.subject),
        "sender": safe_cell(candidate.sender),
    }


def read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8-sig")
    except FileNotFoundError:
        raise SetError(f"{path.name} is missing") from None
    except UnicodeDecodeError:
        raise SetError(f"{path.name} is not UTF-8; save it as UTF-8") from None


def write_csv(path: Path, columns: Sequence[str], rows: Iterable[dict[str, str]]) -> None:
    # The byte order mark makes Excel read the file as UTF-8
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, columns)
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path: Path, columns: Sequence[str]) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(read_text(path), newline=""))
    missing = set(columns) - set(reader.fieldnames or [])
    if missing:
        raise SetError(f"{path.name}: missing columns {', '.join(sorted(missing))}")
    rows = []
    for raw in reader:
        row = {name: (raw.get(name) or "").strip() for name in columns}
        if any(row.values()):
            rows.append(row)
    return rows


def read_log(folder: Path, system: str) -> Log:
    return parse_log(read_text(folder / f"{system}-log.txt"), system)


def action_rows(logs: dict[str, Log]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for system, log in logs.items():
        for day, text in log.actions:
            number = f"A{len(rows) + 1:03d}"
            values = (number, system, str(day), safe_cell(text), "")
            row = dict(zip(ACTION_COLUMNS, values, strict=True))
            rows.append(row)
    return rows


def write_collected(
    folder: Path, found: Sequence[Candidate], logs: dict[str, Log], extra: dict[str, Any]
) -> None:
    """labels.csv, key.json and actions.csv. Refuses to replace labels."""
    if (folder / LABELS).exists():
        raise SetError(f"{LABELS} already exists; move it away first to start over")
    home = get_settings().zone()
    labels = []
    sources = {}
    for number, (item, candidate) in enumerate(blind_order(found), start=1):
        row = label_row(number, item, candidate, home)
        labels.append(row)
        source = Source(candidate.system, candidate.appeared_at, candidate.held)
        sources[row["id"]] = {**asdict(source), "appeared_at": source.appeared_at.isoformat()}
    key = {**extra, "sources": sources}
    (folder / KEY).write_text(json.dumps(key, indent=1), encoding="utf-8")
    write_csv(folder / ACTIONS, ACTION_COLUMNS, action_rows(logs))
    write_csv(folder / LABELS, LABEL_COLUMNS, labels)


# ---- Reading labels ----


def true_due(text: str, home: tzinfo, where: str) -> datetime | str | None:
    if text == "":
        return None
    if text.casefold() in (NO_TIME, AMBIGUOUS):
        return text.casefold()
    return read_time(text, home, where)


def read_row(raw: dict[str, str], number: int, home: tzinfo) -> Row:
    where = f"{LABELS}, row {number}"
    valid = raw["valid"].casefold()
    if valid not in VALID:
        raise SetError(f"{where}: valid must be y, n or drop")
    if not raw["id"] and valid != "y":
        raise SetError(f"{where}: a row added for a missed item must be y")
    read = raw["due_read"]
    if read == UNREAD_DUE and valid == "y":
        raise SetError(f"{where}: fill in due_read from due_text, or write none")
    has_time = read.casefold() not in ("", NO_TIME, UNREAD_DUE)
    return Row(
        id=raw["id"],
        # A missed item needs no number of its own
        item=raw["item"] or f"row {number}",
        valid=valid,
        true_due=true_due(raw["true_due"], home, f"{where}, true_due"),
        due_read=read_time(read, home, f"{where}, due_read") if has_time else None,
        received_at=read_time(raw["received"], home, f"{where}, received")
        if raw["received"]
        else None,
    )


def in_window(row: Row, window: Window, required: bool) -> bool:
    if row.received_at is None:
        if required and row.valid == "y":
            raise SetError(f"{LABELS}: item {row.item}: fill in received")
        return True
    return window.start <= row.received_at < window.end


def read_labels(folder: Path, sources: dict[str, Source], home: tzinfo) -> list[Row]:
    raw = read_csv(folder / LABELS, LABEL_COLUMNS)
    # Row 1 is the header, as a spreadsheet shows it
    rows = [read_row(r, n, home) for n, r in enumerate(raw, start=2)]
    ids = [row.id for row in rows if row.id]
    if len(ids) != len(set(ids)) or set(ids) != set(sources):
        raise SetError(f"{LABELS}: its ids are not the ones collect wrote; delete no rows")
    return rows


# ---- Scores ----


def due_by_item(rows: Iterable[Row]) -> dict[str, datetime | str]:
    """The true due time of every true item, given on any of its rows."""
    given: dict[str, set[datetime | str]] = defaultdict(set)
    for row in rows:
        if row.valid != "y":
            continue
        values = given[row.item]
        if row.true_due is not None:
            values.add(row.true_due)
    wrong = sorted(item for item, values in given.items() if len(values) != 1)
    if wrong:
        named = ", ".join(wrong[:10])
        raise SetError(f"{LABELS}: these items need exactly one true_due: {named}")
    return {item: next(iter(values)) for item, values in given.items()}


def ratio(hits: int, total: int, enough: bool) -> dict[str, float | int | None]:
    value = round(hits / total, 3) if enough and total else None
    return {"hits": hits, "total": total, "value": value}


def due_result(due: datetime | str, row: Row, source: Source) -> str:
    """How the system did on the item's due time."""
    if due == AMBIGUOUS:
        # Giving no time, or holding the item for review, both flag it
        return "flagged" if row.due_read is None or source.held else "guessed"
    if due == NO_TIME:
        return "no_time"
    return "right" if row.due_read == due else "wrong"


def delays(firsts: Sequence[tuple[Row, Source]], home: tzinfo) -> dict[str, int]:
    """Local days from receipt to the item appearing."""
    names = {0: "same_day", 1: "next_day"}
    out = Counter({"same_day": 0, "next_day": 0, "later": 0})
    for row, source in firsts:
        if row.received_at is None:
            continue
        appeared = source.appeared_at.astimezone(home).date()
        days = (appeared - row.received_at.astimezone(home).date()).days
        out[names.get(max(days, 0), "later")] += 1
    return dict(out)


def exact_delay(firsts: Sequence[tuple[Row, Source]]) -> dict[str, float | int | None]:
    """Sinan only: the agents' lists are daily."""
    waits = [s.appeared_at - r.received_at for r, s in firsts if r.received_at is not None]
    minutes = [wait.total_seconds() / 60 for wait in waits]
    return {
        "median_minutes": round(statistics.median(minutes), 1) if minutes else None,
        "over_one_hour": sum(wait > LATE for wait in waits),
    }


def score_system(
    system: str,
    rows: Sequence[Row],
    sources: dict[str, Source],
    due: dict[str, datetime | str],
    home: tzinfo,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """The metrics of one system, and a detail line per candidate."""
    mine = [(row, sources[row.id]) for row in rows if row.id and sources[row.id].system == system]
    mine.sort(key=lambda pair: pair[1].appeared_at)
    matched: dict[str, list[tuple[Row, Source]]] = defaultdict(list)
    for row, source in mine:
        if row.valid == "y":
            matched[row.item].append((row, source))
    false = sum(row.valid == "n" for row, _ in mine)
    # The last report of an item counts for its due time: a later email may
    # have changed it, and true_due is the final one
    results = {item: due_result(due[item], *found[-1]) for item, found in matched.items()}
    firsts = [found[0] for found in matched.values()]
    tally = Counter(results.values())
    enough = len(due) >= MIN_TRUE
    scores: dict[str, Any] = {
        "candidates": len(mine),
        "recall": ratio(len(matched), len(due), enough),
        "precision": ratio(len(matched), len(matched) + false, enough),
        "duplicates": len(mine) - len(matched) - false,
        "due_accuracy": ratio(tally["right"], tally["right"] + tally["wrong"], enough),
        "ambiguous_due": {"flagged": tally["flagged"], "guessed": tally["guessed"]},
        "appeared": delays(firsts, home),
    }
    if system == SINAN:
        scores["appeared"] |= exact_delay(firsts)
        scores["held_for_review"] = sum(source.held for _, source in mine)
    last_ids = {found[-1][0].id for found in matched.values()}
    detail = []
    for row, _ in mine:
        result, due_text = "false", ""
        if row.id in last_ids:
            result, due_text = "found", results[row.item]
        elif row.valid == "y":
            result = "duplicate"
        values = (row.id, system, row.item, result, due_text)
        detail.append(dict(zip(DETAIL_COLUMNS, values, strict=True)))
    return scores, detail


def agent_actions(folder: Path) -> dict[str, dict[str, int]]:
    counts = {system: dict.fromkeys(OUTCOMES, 0) for system in SYSTEMS}
    for number, row in enumerate(read_csv(folder / ACTIONS, ACTION_COLUMNS), start=2):
        outcome = row["outcome"].casefold()
        if outcome not in OUTCOMES or row["system"] not in SYSTEMS:
            choices = ", ".join(OUTCOMES)
            raise SetError(f"{ACTIONS}, row {number}: outcome must be one of {choices}")
        counts[row["system"]][outcome] += 1
    return counts


def load_key(folder: Path) -> tuple[dict[str, Any], dict[str, Source]]:
    key = json.loads(read_text(folder / KEY))
    sources = {}
    for row_id, raw in key["sources"].items():
        when = datetime.fromisoformat(raw["appeared_at"])
        sources[row_id] = Source(raw["system"], when, raw["held"])
    return key, sources


def score(folder: Path) -> dict[str, Any]:
    home = get_settings().zone()
    key, sources = load_key(folder)
    start, end = date.fromisoformat(key["start"]), date.fromisoformat(key["end"])
    window = make_window(start, end, home)
    labeled = read_labels(folder, sources, home)
    kept = [row for row in labeled if row.valid != "drop"]
    rows = [row for row in kept if in_window(row, window, key["from_database"])]
    due = due_by_item(rows)
    actions = agent_actions(folder)
    for name, number in key["sinan_actions"].items():
        actions[SINAN][name] += number
    systems = {}
    detail = []
    for system in SYSTEMS:
        scores, lines = score_system(system, rows, sources, due, home)
        scores["actions"] = actions[system]
        if system in AGENTS:
            scores["missed_runs"] = key["missed_runs"][system]
        systems[system] = scores
        detail.extend(lines)
    found = {row.item for row in rows if row.valid == "y" and row.id}
    write_csv(folder / DETAIL, DETAIL_COLUMNS, detail)
    return {
        "start": key["start"],
        "end": key["end"],
        "true_items": len(due),
        "found_by_none": len(set(due) - found),
        # False: too few true items, so the report gives counts only
        "percentages": len(due) >= MIN_TRUE,
        "dropped": len(labeled) - len(kept),
        "outside_window": len(kept) - len(rows),
        "systems": systems,
    }


# ---- Commands ----


def check(folder: Path, start: date, end: date) -> dict[str, Any]:
    out = {}
    for system in AGENTS:
        log = read_log(folder, system)
        out[system] = {
            "days": len(log.days),
            "entries": len(log.entries),
            "actions": len(log.actions),
            "missed_runs": missed_runs(log.days, start, end),
        }
    return out


def collect(folder: Path, start: date, end: date, sinan_log: bool) -> dict[str, Any]:
    home = get_settings().zone()
    window = make_window(start, end, home)
    logs = {system: read_log(folder, system) for system in AGENTS}
    mails: list[Mail] = []
    found: list[Candidate] = []
    written: dict[str, int] = {}
    if sinan_log:
        logs[SINAN] = read_log(folder, SINAN)
    else:
        with Session(get_engine()) as session:
            mails = load_mail(session, window)
            found = [from_hit(hit) for hit in load_hits(session, window)]
            written = action_counts(session, window)
    for system, log in logs.items():
        found.extend(from_entry(system, entry, mails, home) for entry in log.entries)
    missed = {system: missed_runs(logs[system].days, start, end) for system in AGENTS}
    extra = {
        "start": str(start),
        "end": str(end),
        "from_database": not sinan_log,
        "missed_runs": missed,
        "sinan_actions": written,
    }
    write_collected(folder, found, logs, extra)
    return {
        "candidates": {s: sum(c.system == s for c in found) for s in SYSTEMS},
        "out_of_scope": sum(not c.scored for c in found),
        "no_email_found": sum(c.received_at is None for c in found),
        "due_to_fill_in": sum(not c.understood for c in found),
        "actions_to_label": sum(len(log.actions) for log in logs.values()),
        "missed_runs": missed,
    }


def private_folder(path: Path, fictional: bool) -> Path:
    folder = path.resolve()
    if not folder.is_dir():
        raise SetError("the folder does not exist")
    if not fictional and folder.is_relative_to(ROOT):
        raise SetError("the folder must be outside the repository: it holds real mail")
    return folder


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m evals.compare", description=__doc__)
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    parser.add_argument("step", choices=("check", "collect", "score"))
    parser.add_argument("folder", type=Path)
    parser.add_argument("--start", type=date.fromisoformat, default=START)
    parser.add_argument("--end", type=date.fromisoformat, default=END)
    parser.add_argument(
        "--sinan-log",
        action="store_true",
        help="fictional mail only: read Sinan's side from sinan-log.txt, not the database",
    )
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> dict[str, Any]:
    folder = private_folder(args.folder, args.sinan_log)
    if args.step == "check":
        return check(folder, args.start, args.end)
    if args.step == "collect":
        return collect(folder, args.start, args.end, args.sinan_log)
    return score(folder)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = run(args)
    except SetError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # A traceback or message could quote a row, so only the class is shown
        print(f"Failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
