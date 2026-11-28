"""Executor entry point: runs approved or granted actions.

This is the only module that can write to external services. It reads
ExecutorSettings, not Settings: it holds the private key that opens write
and calendar tokens, and never the key for read tokens (ADR 0021,
decision 1). It opens no port; it polls the database every 10 seconds
(decision 4) and runs what passes its own rechecks (app/actions/executor.py).

Demo mode runs actions against fakes. Live mode has no real provider until
the Gmail writer (Issue #100), so it stays idle; without the private key it
stays idle too.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.actions.executor import Deps, tick
from app.config import ExecutorSettings
from app.logredact import install_redaction
from app.providers.actions import ActionProvider, TokenSource
from app.providers.fakes import FakeActions, FakeTokens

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
    """Fakes in demo mode; None in live mode until real providers exist."""
    if settings.sinan_mode == "demo":
        tokens = FakeTokens()
        return FakeActions(), lambda _session: tokens
    return None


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
        log.info("No action provider in live mode yet: actions stay off")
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
