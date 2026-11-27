"""Scheduled jobs. The worker queues these itself, on the cron lines below (UTC)."""

import logging

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert

from app.db import Database
from app.models import Organization, WorkerHeartbeat
from app.models.system import HEARTBEAT_ID
from app.services.deploy import organizations_to_sync, prune_run_lists
from app.tasks import procrastinate_app
from app.tasks.billing import reconcile_all, settle_open_attempts
from app.tasks.context import get_context
from app.tasks.deploy import enforce_all
from app.tasks.offboarding import sweep_files
from app.tasks.sync import request_sync

logger = logging.getLogger(__name__)


async def record_heartbeat(db: Database) -> None:
    async with db.session() as session:
        await session.execute(
            insert(WorkerHeartbeat)
            .values(id=HEARTBEAT_ID, beat_at=func.now())
            .on_conflict_do_update(
                index_elements=[WorkerHeartbeat.id], set_={"beat_at": func.now()}
            )
        )
        await session.commit()


async def retry_stalled_jobs() -> int:
    """Put back in the queue the jobs a worker was running when it died.

    Such a job stays marked as running for ever. It is never tried again, and it
    keeps its lock, so no later job for the same mailbox can run either. The queue
    knows which workers have stopped reporting in; their jobs are queued again
    here. Every job in FooterPilot is safe to run twice.
    """
    manager = procrastinate_app.job_manager
    stalled = list(await manager.get_stalled_jobs())
    for job in stalled:
        await manager.retry_job(job)
        logger.warning("job of a stopped worker queued again task=%s id=%s", job.task_name, job.id)
    return len(stalled)


async def sync_all(db: Database) -> int:
    """Queue a directory sync for every connected organisation."""
    async with db.session() as session:
        org_ids = await organizations_to_sync(session)
        for org_id in org_ids:
            await request_sync(session, await session.get(Organization, org_id))
    logger.info("hourly sync queued organisations=%s", len(org_ids))
    return len(org_ids)


@procrastinate_app.periodic(cron="*/5 * * * *")
@procrastinate_app.task(name="periodic.heartbeat", queue="default")
async def heartbeat(timestamp: int) -> None:
    """Every five minutes: proof that the worker is alive and getting through its queue.

    It writes the time to the database, where `/healthz/worker` reads it, and logs a
    line. If these stop, nothing else is being processed either.
    """
    await record_heartbeat(get_context().db)
    logger.info("worker heartbeat scheduled_for=%s", timestamp)


@procrastinate_app.periodic(cron="*/10 * * * *")
@procrastinate_app.task(name="periodic.retry_stalled", queue="default")
async def retry_stalled(timestamp: int) -> None:
    """Every ten minutes: rescue the jobs of a worker that stopped mid-job."""
    await retry_stalled_jobs()


@procrastinate_app.periodic(cron="*/10 * * * *")
@procrastinate_app.task(name="periodic.sweep_files", queue="default")
async def sweep_deleted_accounts_files(timestamp: int) -> None:
    """Every ten minutes: remove the stored images of accounts that were deleted."""
    context = get_context()
    await sweep_files(context.db, context.storage)


@procrastinate_app.periodic(cron="*/10 * * * *")
@procrastinate_app.task(name="periodic.settle_checkout_attempts", queue="default")
async def settle_checkout_attempts(timestamp: int) -> None:
    """Every ten minutes: ask Razorpay what became of checkouts that were sent and
    never answered."""
    context = get_context()
    if context.billing is not None:
        await settle_open_attempts(context.db, context.billing)


@procrastinate_app.periodic(cron="0 * * * *")
@procrastinate_app.task(name="periodic.hourly_sync", queue="default")
async def hourly_sync(timestamp: int) -> None:
    """Every hour: pick up new hires and changed details. Each sync then updates the
    signatures of the people who changed."""
    await sync_all(get_context().db)


@procrastinate_app.periodic(cron="15 3 * * *")
@procrastinate_app.task(name="periodic.prune_run_lists", queue="default")
async def prune_lists(timestamp: int) -> None:
    """Once a day: delete the per-mailbox lists of runs that applied the signature
    more than a week ago. They are only needed while a run is going."""
    async with get_context().db.session() as session:
        removed = await prune_run_lists(session)
    logger.info("old run lists deleted rows=%s", removed)


@procrastinate_app.periodic(cron="30 3 * * *")
@procrastinate_app.task(name="periodic.daily_enforce", queue="default")
async def daily_enforce(timestamp: int) -> None:
    """Once a day: overwrite signatures that employees changed themselves."""
    await enforce_all(get_context().db)


@procrastinate_app.periodic(cron="0 2 * * *")
@procrastinate_app.task(name="periodic.daily_billing", queue="default")
async def daily_billing(timestamp: int) -> None:
    """Once a day: confirm each subscription's state with Razorpay, in case a
    webhook never arrived."""
    context = get_context()
    if context.billing is not None:
        await reconcile_all(context.db, context.billing)
