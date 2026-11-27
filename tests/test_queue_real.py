"""One job through the real queue in Postgres.

Every other test replaces the queue with an in-memory one. This one uses the real
connector, the queue's own schema and a real worker run, so that a problem with any
of those (a Postgres version, the schema, the event loop on this platform) shows up
here and not on the first deploy.
"""

import logging

import psycopg

from app.config import get_settings
from app.tasks import procrastinate_app
from app.tasks.periodic import retry_stalled_jobs
from app.tasks.system import ping
from tests.helpers import ensure_queue_schema


async def test_a_job_runs_through_the_real_postgres_queue(schema, monkeypatch, caplog):
    # Scheduled jobs off: a worker that starts shortly after one of their times
    # would queue it, and those need the app's services.
    monkeypatch.setattr(procrastinate_app.periodic_registry, "periodic_tasks", {})
    dsn = get_settings().database_dsn

    await ensure_queue_schema()  # as `python -m app.cli migrate` installs it
    async with procrastinate_app.open_async():
        job_id = await ping.configure(lock="smoke-test").defer_async(message="through postgres")
        with caplog.at_level(logging.INFO, logger="app.tasks.system"):
            await procrastinate_app.run_worker_async(queues=["default"], wait=False)

    assert "ping task executed message=through postgres" in caplog.text
    async with await psycopg.AsyncConnection.connect(dsn) as connection:
        row = await (
            await connection.execute(
                "SELECT status::text, attempts FROM procrastinate_jobs WHERE id = %s", (job_id,)
            )
        ).fetchone()
    assert row == ("succeeded", 1)


async def test_a_job_left_running_by_a_worker_that_died_is_queued_again(schema, monkeypatch):
    """Such a job would otherwise stay "running" for ever, and keep its lock, so no
    later job for the same mailbox could run."""
    monkeypatch.setattr(procrastinate_app.periodic_registry, "periodic_tasks", {})
    dsn = get_settings().database_dsn

    async def status_of(job_id: int) -> str:
        async with await psycopg.AsyncConnection.connect(dsn) as connection:
            row = await (
                await connection.execute(
                    "SELECT status::text FROM procrastinate_jobs WHERE id = %s", (job_id,)
                )
            ).fetchone()
        return row[0]

    await ensure_queue_schema()
    async with procrastinate_app.open_async():
        job_id = await ping.configure(lock="left-behind").defer_async(message="left behind")
        # A worker took the job and was killed: it is marked as running, and no
        # worker is reporting in for it.
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as connection:
            await connection.execute(
                "UPDATE procrastinate_jobs SET status = 'doing' WHERE id = %s", (job_id,)
            )
        assert await retry_stalled_jobs() == 1
        assert await status_of(job_id) == "todo"
        assert await retry_stalled_jobs() == 0  # nothing else is touched

        await procrastinate_app.run_worker_async(queues=["default"], wait=False)
    assert await status_of(job_id) == "succeeded"
