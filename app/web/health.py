"""Health checks for the host and for an uptime monitor.

    /healthz          the web process can reach the database
    /healthz/worker   the worker is running and keeping up with its queue

The first says nothing about the worker, and a healthy web process with a stalled
worker looks fine while no signature is being updated. Point a monitor at the
second one. It fails when:

- the worker has not finished its five-minute heartbeat job lately (it is down or
  stuck), or
- some job has been waiting to run for a long time (the worker is alive but is not
  getting through its work, on any queue), or
- some job has been running for a long time (it hangs, or the worker that had it
  died and it has not been queued again yet).

"ok" means none of these is the case. It does not prove that every piece of work
succeeded: failures are reported in the logs and on the pages they belong to.
"""

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import WorkerHeartbeat

router = APIRouter()
logger = logging.getLogger(__name__)

# The heartbeat runs every five minutes. Two missed beats, and a little slack.
WORKER_STALE_AFTER = timedelta(minutes=12)
# No job should wait this long. A full "Apply to everyone" clears in a few minutes.
BACKLOG_AFTER = timedelta(minutes=15)

# No job runs anywhere near this long: a mailbox takes seconds, a directory sync a
# minute or two. (Jobs of a dead worker are queued again every ten minutes.)
STUCK_AFTER = timedelta(minutes=30)

# How long the job that has been running longest has been running.
_LONGEST_RUNNING = text(
    """
    SELECT EXTRACT(EPOCH FROM max(now() - started.at))
    FROM procrastinate_jobs AS job
    JOIN LATERAL (
        SELECT max(event.at) AS at
        FROM procrastinate_events AS event
        WHERE event.job_id = job.id AND event.type = 'started'
    ) AS started ON true
    WHERE job.status = 'doing'
    """
)

# How long the job that has waited longest has been ready to run, across all queues.
# A job put off until later (a retry, a scheduled job) counts from the time it was
# due, not from when it was queued.
_OLDEST_WAITING = text(
    """
    SELECT EXTRACT(EPOCH FROM max(now() - COALESCE(job.scheduled_at, queued.at)))
    FROM procrastinate_jobs AS job
    LEFT JOIN LATERAL (
        SELECT min(event.at) AS at
        FROM procrastinate_events AS event
        WHERE event.job_id = job.id AND event.type = 'deferred'
    ) AS queued ON true
    WHERE job.status = 'todo' AND (job.scheduled_at IS NULL OR job.scheduled_at <= now())
    """
)


@router.get("/healthz", include_in_schema=False)
async def healthz(request: Request) -> JSONResponse:
    try:
        await request.app.state.db.ping()
    except Exception:
        logger.exception("health check failed: database unreachable")
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ok"})


async def _queue_seconds(session: AsyncSession) -> tuple[int, int]:
    """Seconds the longest-waiting job has been ready to run, and seconds the
    longest-running job has been running. Zero when there is none."""
    try:
        waiting = (await session.execute(_OLDEST_WAITING)).scalar_one_or_none()
        running = (await session.execute(_LONGEST_RUNNING)).scalar_one_or_none()
    except ProgrammingError:
        # The queue's tables do not exist (a database that was never migrated with
        # `python -m app.cli migrate`): there is nothing to measure.
        await session.rollback()
        return 0, 0
    return max(0, int(waiting or 0)), max(0, int(running or 0))


@router.get("/healthz/worker", include_in_schema=False)
async def worker_health(request: Request) -> JSONResponse:
    try:
        async with request.app.state.db.session() as session:
            beat_at = (await session.execute(select(WorkerHeartbeat.beat_at))).scalar_one_or_none()
            waiting, running = await _queue_seconds(session)
    except Exception:
        logger.exception("worker health check failed: database unreachable")
        return JSONResponse({"status": "unavailable"}, status_code=503)
    if beat_at is None:
        return JSONResponse({"status": "no heartbeat yet"}, status_code=503)
    report = {
        "seconds_since_heartbeat": int((datetime.now(UTC) - beat_at).total_seconds()),
        "oldest_waiting_job_seconds": waiting,
        "longest_running_job_seconds": running,
    }
    if report["seconds_since_heartbeat"] > WORKER_STALE_AFTER.total_seconds():
        return JSONResponse({"status": "stale", **report}, status_code=503)
    if waiting > BACKLOG_AFTER.total_seconds():
        return JSONResponse({"status": "backlog", **report}, status_code=503)
    if running > STUCK_AFTER.total_seconds():
        return JSONResponse({"status": "stuck", **report}, status_code=503)
    return JSONResponse({"status": "ok", **report})
