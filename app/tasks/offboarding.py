"""Removing the stored files of accounts that have been deleted.

Deleting an account writes a `PendingFileRemoval` in the same transaction. The
sweep below works through those records every ten minutes. It does not depend on a
job having been queued at the right moment, so nothing is lost if the queue or the
storage is unavailable when the account is deleted.
"""

import contextlib
import logging
from datetime import UTC, datetime, timedelta

from procrastinate import exceptions
from sqlalchemy import select

from app.db import Database
from app.models import PendingFileRemoval
from app.storage import Storage, check_prefix
from app.tasks import procrastinate_app
from app.tasks.context import get_context

logger = logging.getLogger(__name__)

# A folder is swept again and again for this long after the account was deleted. A
# directory sync that was running at that moment can still upload a photo into it
# afterwards; the later sweeps remove that too.
KEEP_SWEEPING_FOR = timedelta(hours=24)
# Failed sweeps in a row (one every ten minutes) before it is reported as an error.
REPORT_AFTER_FAILURES = 6


async def sweep_files(
    db: Database, storage: Storage, now: datetime | None = None
) -> dict[str, int]:
    """Remove the stored files of every deleted account that still has a record.

    Returns counts: folders swept, files removed, sweeps that failed, records closed.
    """
    now = now or datetime.now(UTC)
    counts = {"swept": 0, "files": 0, "failed": 0, "closed": 0}
    async with db.session() as session:
        ids = list(
            (
                await session.execute(
                    select(PendingFileRemoval.id).order_by(PendingFileRemoval.requested_at)
                )
            ).scalars()
        )
    for record_id in ids:
        # Each folder in its own transaction: one that fails does not hold up the rest.
        async with db.session() as session:
            record = await session.get(PendingFileRemoval, record_id)
            if record is None:
                continue
            try:
                check_prefix(record.prefix)
                removed = await storage.delete_prefix(record.prefix)
            except Exception as error:
                record.failures += 1
                record.last_error = f"{type(error).__name__}: {error}"[:500]
                counts["failed"] += 1
                # Reported as an error once an hour: until it is fixed, a deleted
                # customer's images are still publicly reachable.
                level = (
                    logging.ERROR
                    if record.failures % REPORT_AFTER_FAILURES == 0
                    else logging.WARNING
                )
                logger.log(
                    level,
                    "stored files not removed prefix=%s failures=%s",
                    record.prefix,
                    record.failures,
                    exc_info=True,
                )
            else:
                counts["swept"] += 1
                counts["files"] += removed
                record.failures, record.last_error, record.last_swept_at = 0, None, now
                if removed:
                    logger.info("stored files removed prefix=%s files=%s", record.prefix, removed)
                if now - record.requested_at >= KEEP_SWEEPING_FOR:
                    await session.delete(record)
                    counts["closed"] += 1
            await session.commit()
    return counts


@procrastinate_app.task(name="offboarding.sweep_files", queue="default")
async def sweep_files_task() -> None:
    context = get_context()
    await sweep_files(context.db, context.storage)


async def request_sweep() -> None:
    """Ask for a sweep now, so a deleted account's files go within moments and not at
    the next ten-minute mark. Only a shortcut: the scheduled sweep does not need it."""
    with contextlib.suppress(exceptions.AlreadyEnqueued):
        await sweep_files_task.configure(queueing_lock="offboarding-sweep").defer_async()
