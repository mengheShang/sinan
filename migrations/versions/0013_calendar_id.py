"""Add `accounts.calendar_id`: the Sinan calendar an account may write to.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-01

ADR 0021, decision 3, and Issue #104 (owner decision of 2026-12-01: a
Dashboard setting). `calendar.events` cannot be limited to one calendar on
Google's side, so Sinan limits it in code: the Executor refuses any calendar
action whose target calendar is not this account's `calendar_id`.

- `calendar_id` is empty until the owner enters it on the Accounts page.
- A CHECK keeps it to an address-like Google calendar ID, at most 254
  characters, so nothing else can be stored there.

Downgrade drops the column; calendar actions are then refused until it is
set again.

Constraint names follow the naming convention in app/db/base.py.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CALENDAR_ID = (
    "calendar_id IS NULL OR (length(calendar_id) <= 254"
    " AND calendar_id ~ '^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$')"
)


def upgrade() -> None:
    op.add_column("accounts", sa.Column("calendar_id", sa.Text(), nullable=True))
    op.create_check_constraint("ck_accounts_calendar_id", "accounts", CALENDAR_ID)


def downgrade() -> None:
    op.drop_constraint("ck_accounts_calendar_id", "accounts", type_="check")
    op.drop_column("accounts", "calendar_id")
