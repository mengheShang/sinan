"""Add `grants.label`: the Sinan label a label grant applies.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-01

ADR 0021, decision 5, amended 2026-12-01 (Issue #102): a grant that
includes the `label` kind names its own label, which starts with "Sinan/".

- `label` is set exactly when `kinds` contains 'label', and then starts
  with "Sinan/", has a name after it, and is at most 86 characters (the
  prefix and the writer's 80-character limit). A CHECK enforces both.
- It is part of the grant's scope, so the 0009 trigger already keeps it
  fixed: it compares every column but `paused_at`, `revoked_at` and
  `updated_at`.

Existing grants have no `label` kind (none exist yet), so the column starts
empty and the CHECK holds. Downgrade refuses while any grant has a label.

Constraint names follow the naming convention in app/db/base.py.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LABEL = (
    "(label IS NOT NULL) = ('label' = ANY(kinds))"
    " AND (label IS NULL OR (label LIKE 'Sinan/_%' AND length(label) <= 86))"
)


def upgrade() -> None:
    op.add_column("grants", sa.Column("label", sa.Text(), nullable=True))
    op.create_check_constraint("ck_grants_label", "grants", LABEL)


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(sa.text("SELECT count(*) FROM grants WHERE label IS NOT NULL")).scalar()
    if count:
        raise RuntimeError(f"{count} grant(s) have a label, which needs migration 0012")
    op.drop_constraint("ck_grants_label", "grants", type_="check")
    op.drop_column("grants", "label")
