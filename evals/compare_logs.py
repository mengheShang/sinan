"""Read the agents' daily logs for the comparison (docs/comparison-duet.md).

A log is a plain text file the owner pastes each daily list into, under a
heading with the date of the run:

    # 2026-12-18
    Homework 3 | Dec 20, 11:59 PM PST | Homework 3 posted | Example Staff
    ACTION | offered to add a calendar event | 9:02 pm

    # 2026-12-19
    None

Logs hold real subjects. Nothing here prints them, and an error names the
file and line number only.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from app.extraction.deadlines import parse_due
from evals.dataset import SetError

HEADING = re.compile(r"^#*\s*(\d{4}-\d{2}-\d{2})\s*$")
BULLET = re.compile(r"^(?:[-*•]\s+|\d+[.)]\s+)")
NOTHING = ("none", "none.")
ACTION = "action"
NO_DUE = ("", "-", "none", "n/a", "no due date", "no due time", "no deadline", "not specified")
# The daily run is at 9 pm in the owner's zone
RUN_AT = time(21, 0)
FIELDS = 4


@dataclass(frozen=True)
class Entry:
    """One line an agent reported."""

    recorded_on: date
    title: str
    due_text: str
    subject: str
    sender: str


@dataclass(frozen=True)
class Log:
    entries: list[Entry]
    # What an agent did or offered to do, as the owner wrote it down
    actions: list[tuple[date, str]]
    days: frozenset[date]


def read_day(text: str, where: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise SetError(f"{where}: not a real date") from None


def split_line(line: str, day: date, where: str) -> Entry:
    parts = [part.strip() for part in line.strip("|").split("|")]
    if len(parts) < FIELDS:
        raise SetError(f"{where}: expected title | due time | subject | sender")
    # A subject may hold the separator itself; the other three rarely do
    subject = " | ".join(parts[2:-1])
    if not parts[0]:
        raise SetError(f"{where}: the title is empty")
    return Entry(day, parts[0], parts[1], subject, parts[-1])


def parse_log(text: str, name: str) -> Log:
    entries: list[Entry] = []
    actions: list[tuple[date, str]] = []
    # Lines seen under each date, so a day left empty is noticed
    seen: dict[date, int] = {}
    day: date | None = None
    for number, raw in enumerate(text.splitlines(), start=1):
        where = f"{name} log, line {number}"
        line = BULLET.sub("", raw.strip())
        if not line:
            continue
        heading = HEADING.match(line)
        if heading is not None:
            day = read_day(heading.group(1), where)
            if day in seen:
                raise SetError(f"{where}: this date already has a heading")
            seen[day] = 0
            continue
        if day is None:
            raise SetError(f"{where}: put a date heading such as # 2026-12-18 first")
        seen[day] += 1
        if line.casefold() in NOTHING:
            continue
        head, _, rest = line.partition("|")
        if head.strip().casefold() == ACTION:
            actions.append((day, rest.strip()))
            continue
        entries.append(split_line(line, day, where))
    if 0 in seen.values():
        raise SetError(f"{name} log: a date has no lines; write None when the list was empty")
    return Log(entries, actions, frozenset(seen))


def missed_runs(days: Iterable[date], start: date, end: date) -> int:
    """Daily runs with no heading, from the first window day to the day after
    the last, when the final run covers the last evening."""
    total = (end - start).days + 2
    expected = {start + timedelta(days=n) for n in range(total)}
    return len(expected - set(days))


def run_time(day: date, home: tzinfo) -> datetime:
    local = datetime.combine(day, RUN_AT, tzinfo=home)
    return local.astimezone(UTC)


def read_due(text: str, sent_at: datetime, home: tzinfo) -> tuple[datetime | None, bool]:
    """(due time, understood). No due time at all is understood too.

    A date with no time reads as 23:59 in the owner's zone, the rule Sinan's
    own due times follow (ADR 0016), so neither side gains from it.
    """
    if text.strip().casefold() in NO_DUE:
        return None, True
    parsed = parse_due(text, sent_at, home)
    return parsed.due_at, parsed.due_at is not None
