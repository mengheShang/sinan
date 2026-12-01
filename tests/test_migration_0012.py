"""Migration 0012: `grants.label`, upgrade and downgrade.

The downgrade runs on a sibling database of its own. Every value is fictional.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory

from app.db.models import Account, Grant
from tests.conftest import alembic_config

pytestmark = pytest.mark.db


def test_0012_follows_0011(db_url: str) -> None:
    script = ScriptDirectory.from_config(alembic_config(db_url))
    assert script.get_revision("0012").down_revision == "0011"


@pytest.fixture
def sibling(db_url: str) -> Iterator[str]:
    base = sa.make_url(db_url)
    name = f"{base.database}_s12"
    admin = sa.create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(sa.text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name).render_as_string(hide_password=False)
    command.upgrade(alembic_config(url), "head")
    yield url
    with admin.connect() as c:
        c.execute(sa.text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    admin.dispose()


def label_grant(url: str) -> None:
    engine = sa.create_engine(url)
    with engine.begin() as c:
        account = c.execute(
            sa.insert(Account)
            .values(provider="gmail", email="student@example.edu", role="personal")
            .returning(Account.id)
        ).scalar_one()
        c.execute(
            sa.insert(Grant).values(
                account_id=account,
                senders=["news@lists.example.org"],
                kinds=["label"],
                label="Sinan/News",
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
    engine.dispose()


def test_downgrade_then_upgrade(sibling: str) -> None:
    cfg = alembic_config(sibling)
    command.downgrade(cfg, "0011")
    engine = sa.create_engine(sibling)
    try:
        with engine.connect() as c:
            names = {col["name"] for col in sa.inspect(c).get_columns("grants")}
        assert "label" not in names
    finally:
        engine.dispose()
    command.upgrade(cfg, "head")
    label_grant(sibling)


def test_downgrade_refuses_while_a_grant_has_a_label(sibling: str) -> None:
    label_grant(sibling)
    with pytest.raises(RuntimeError, match="need"):
        command.downgrade(alembic_config(sibling), "0011")
