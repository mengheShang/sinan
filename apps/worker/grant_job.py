"""The Worker's grant step, after extraction (ADR 0021, decision 5).

It only inserts pending action rows, and may pause a grant over its cap;
the Executor rechecks and runs the actions. Counts only in the log.
"""

import logging
from datetime import UTC, datetime

from app.actions.grant_queue import QueueCounts, enqueue
from apps.worker.sync_job import SessionFactory

log = logging.getLogger("sinan.worker.grants")


def enqueue_all(sessions: SessionFactory) -> QueueCounts | None:
    try:
        with sessions() as session:
            counts = enqueue(session, datetime.now(UTC))
    except Exception as exc:
        log.warning("Grant step failed: %s", type(exc).__name__)
        return None
    if counts.queued or counts.paused:
        log.info("Grants: %d queued, %d paused", counts.queued, counts.paused)
    return counts
