"""Connect the demo mailbox when the API starts in demo mode.

A new user then finds items after signing in, without first connecting the
fake account and waiting for the Worker's next sync. Demo mode only: the token
is fake, and demo data has its own database (see Settings.db_url).
"""

import logging

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.accounts import connect_account
from app.db.models import Account
from app.db.session import get_engine
from app.providers.demo_data import DEMO_EMAIL
from app.providers.oauth import READ_SCOPE
from apps.api.oauth import Connector, get_connector

log = logging.getLogger("sinan.api.demo")

# FakeOAuth accepts any refresh token with this prefix
DEMO_TOKEN = SecretStr("fake-refresh-demo")


def connect_demo(session: Session, conn: Connector) -> None:
    """Connect the demo account, or renew its token on a restart: the API's
    demo key changes with each process, so the old token no longer opens."""
    query = select(Account.role).where(Account.email == DEMO_EMAIL)
    role = session.execute(query).scalar_one_or_none() or "school"
    connect_account(session, conn.cipher, DEMO_EMAIL, role, DEMO_TOKEN, READ_SCOPE, conn.clock())
    session.commit()


def prepare_demo(settings: Settings) -> None:
    """Run at API startup. Does nothing in live mode."""
    if settings.sinan_mode != "demo":
        return
    try:
        with Session(get_engine()) as session:
            connect_demo(session, get_connector())
    except SQLAlchemyError as exc:
        # The API still starts; /health/db reports the database
        log.warning("Demo account not connected: %s", type(exc).__name__)
        return
    log.info("Demo account connected")
