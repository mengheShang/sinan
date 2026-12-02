"""Executor entry point: runs approved or granted actions.

This is the only module that can write to external services. It reads
ExecutorSettings, not Settings: it holds the private key that opens write
and calendar tokens, and never the key for read tokens (ADR 0021,
decision 1). It opens no port; it polls the database every 10 seconds
(decision 4) and runs what passes its own rechecks (app/actions/executor.py).

Demo mode runs actions against fakes. Live mode runs mail actions with the
Gmail writer (Issue #100) and calendar actions with the calendar writer
(Issue #104), using the sealed tokens it opens with its private key, and
sends approved unsubscribe requests itself (Issue #106), which needs no
token. Without the private key or the OAuth client it stays idle.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.actions.executor import Deps, tick
from app.actions.tokens import SealedTokens
from app.config import ExecutorSettings
from app.logredact import install_redaction
from app.providers.actions import ActionProvider, Routed, TokenSource
from app.providers.calendar_write import CalendarWriter
from app.providers.fakes import FakeActions, FakeTokens
from app.providers.gmail_write import GmailWriter
from app.providers.google_oauth import GoogleOAuth
from app.providers.unsubscribe_send import UnsubscribeSender
from app.sealing import Opener

log = logging.getLogger("sinan.executor")

POLL_SECONDS = 10

TokensFor = Callable[[Session], TokenSource]


def heartbeat() -> None:
    log.info("executor heartbeat")


def poll(
    sessions: Callable[[], Session],
    provider: ActionProvider,
    tokens_for: TokensFor,
    cycle: timedelta,
) -> dict[str, int]:
    """One tick; logs counts only, never content."""
    try:
        with sessions() as session:
            deps = Deps(provider, tokens_for(session), cycle)
            counts = tick(session, deps, datetime.now(UTC))
    except Exception as exc:
        log.warning("Executor tick failed: %s", type(exc).__name__)
        return {}
    busy = {name: n for name, n in counts.items() if n}
    if busy:
        log.info("Executor: %s", busy)
    return counts


def providers(settings: ExecutorSettings) -> tuple[ActionProvider, TokensFor] | None:
    """Fakes in demo mode. In live mode the Gmail writer with the sealed
    tokens, or None when the private key or the OAuth client is missing."""
    if settings.sinan_mode == "demo":
        tokens = FakeTokens()
        return FakeActions(), lambda _session: tokens
    key = settings.sinan_executor_private_key
    client_id = settings.google_client_id
    secret = settings.google_client_secret
    if key is None or client_id is None or secret is None:
        return None
    opener = Opener(key.get_secret_value())
    # Refreshing a token needs no redirect URI
    oauth = GoogleOAuth(client_id, secret, redirect_uri="")
    writer = Routed(GmailWriter(), other=UnsubscribeSender(), calendar=CalendarWriter())

    def tokens_for(session: Session) -> TokenSource:
        return SealedTokens(session, opener, oauth)

    return writer, tokens_for


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    install_redaction()
    # Refuses to start on a malformed key or when given the read-token key
    settings = ExecutorSettings()
    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(heartbeat, "interval", seconds=60, id="heartbeat")
    found = providers(settings)
    if settings.sinan_mode == "live" and settings.sinan_executor_private_key is None:
        log.warning("SINAN_EXECUTOR_PRIVATE_KEY is not set: actions stay off")
    elif found is None:
        log.warning("GOOGLE_CLIENT_ID or GOOGLE_CLIENT_SECRET is not set: actions stay off")
    else:
        provider, tokens_for = found
        # Not app.db.session.get_engine: that reads Settings, which refuses the
        # private key this process holds
        engine = create_engine(settings.db_url(), pool_pre_ping=True)
        sessions = sessionmaker(engine)
        cycle = timedelta(minutes=settings.sinan_sync_interval_minutes)
        scheduler.add_job(
            poll,
            "interval",
            args=[sessions, provider, tokens_for, cycle],
            seconds=POLL_SECONDS,
            id="poll",
            next_run_time=datetime.now(UTC),
            max_instances=1,
            coalesce=True,
        )
    log.info("executor started")
    scheduler.start()


if __name__ == "__main__":
    main()
