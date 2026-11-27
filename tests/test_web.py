from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import func, select, text, update

from app.config import get_settings
from app.main import create_app
from app.models import WorkerHeartbeat
from app.tasks.periodic import record_heartbeat
from tests.helpers import ensure_queue_schema


async def test_home_page(client: AsyncClient):
    response = await client.get("/")
    assert response.status_code == 200
    assert "One email signature for your whole company" in response.text
    # Public pages must stay cacheable: no session cookie unless a page needs one.
    assert "set-cookie" not in response.headers


async def test_vendored_scripts_are_served(client: AsyncClient):
    for name in ("htmx-2.0.11.min.js", "alpine-3.17.5.min.js"):
        response = await client.get(f"/static/vendor/{name}")
        assert response.status_code == 200, name


async def test_unknown_page_renders_404(client: AsyncClient):
    response = await client.get("/no-such-page")
    assert response.status_code == 404
    assert "Page not found" in response.text
    assert response.headers["content-type"].startswith("text/html")


async def test_unhandled_error_renders_500(app: FastAPI, client: AsyncClient):
    @app.get("/_test/boom")
    async def boom():
        raise RuntimeError("secret detail")

    response = await client.get("/_test/boom")
    assert response.status_code == 500
    assert "Something went wrong" in response.text
    assert "secret detail" not in response.text


async def test_healthz_ok(require_db, client: AsyncClient):
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_healthz_reports_database_outage(job_queue, monkeypatch):
    # Port 1 is never a Postgres server, so the connection is refused immediately.
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody:nothing@127.0.0.1:1/none")
    get_settings.cache_clear()
    try:
        app = create_app()
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http,
        ):
            response = await http.get("/healthz")
    finally:
        get_settings.cache_clear()
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


async def test_home_links_to_generator_and_signup(client: AsyncClient):
    response = await client.get("/")
    assert 'href="/email-signature-generator"' in response.text
    assert 'href="/signup"' in response.text
    assert '<link rel="canonical" href="http://testserver/">' in response.text


async def test_robots_txt(client: AsyncClient):
    response = await client.get("/robots.txt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    for private in ("/app/", "/auth/", "/dev/", "/generator/"):
        assert f"Disallow: {private}" in response.text
    assert "Sitemap: http://testserver/sitemap.xml" in response.text


async def test_sitemap_lists_public_pages(client: AsyncClient):
    response = await client.get("/sitemap.xml")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    assert "<loc>http://testserver/</loc>" in response.text
    assert "<loc>http://testserver/email-signature-generator</loc>" in response.text


async def test_worker_health_follows_the_heartbeat(db, client: AsyncClient):
    # Nothing recorded yet: a worker has never finished a job on this database.
    response = await client.get("/healthz/worker")
    assert (response.status_code, response.json()) == (503, {"status": "no heartbeat yet"})

    await record_heartbeat(db)
    response = await client.get("/healthz/worker")
    assert response.status_code == 200
    assert response.json()["status"] == "ok" and response.json()["seconds_since_heartbeat"] < 5
    # The web process's own check is separate and says nothing about the worker.
    assert (await client.get("/healthz")).json() == {"status": "ok"}

    # No beat for a quarter of an hour: the worker is down, stuck or far behind.
    async with db.session() as session:
        await session.execute(
            update(WorkerHeartbeat).values(beat_at=datetime.now(UTC) - timedelta(minutes=15))
        )
        await session.commit()
    response = await client.get("/healthz/worker")
    assert response.status_code == 503 and response.json()["status"] == "stale"

    # The next beat puts it right (one row, updated in place).
    await record_heartbeat(db)
    assert (await client.get("/healthz/worker")).status_code == 200
    async with db.session() as session:
        rows = (await session.execute(select(func.count()).select_from(WorkerHeartbeat))).scalar()
    assert rows == 1


async def test_worker_health_notices_a_job_that_has_waited_too_long(db, client: AsyncClient):
    """The worker is alive (its heartbeat is fresh) but is not getting through its
    work: a job on another queue has been ready for twenty minutes."""
    await ensure_queue_schema()
    await record_heartbeat(db)
    assert (await client.get("/healthz/worker")).json()["status"] == "ok"

    async with db.session() as session:
        job_id = (
            await session.execute(
                text(
                    "INSERT INTO procrastinate_jobs (queue_name, task_name, args) "
                    "VALUES ('billing', 'billing.process_event', '{}') RETURNING id"
                )
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO procrastinate_events (job_id, type, at) "
                "SELECT :job, 'deferred', now() - interval '20 minutes' "
                "WHERE NOT EXISTS (SELECT 1 FROM procrastinate_events WHERE job_id = :job)"
            ),
            {"job": job_id},
        )
        await session.execute(
            text(
                "UPDATE procrastinate_events SET at = now() - interval '20 minutes' "
                "WHERE job_id = :job"
            ),
            {"job": job_id},
        )
        await session.commit()
    try:
        response = await client.get("/healthz/worker")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "backlog" and body["oldest_waiting_job_seconds"] >= 1190

        # A job put off until later is not waiting yet.
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE procrastinate_jobs SET scheduled_at = now() + interval '1 hour' "
                    "WHERE id = :job"
                ),
                {"job": job_id},
            )
            await session.commit()
        assert (await client.get("/healthz/worker")).json()["status"] == "ok"
    finally:
        async with db.session() as session:
            await session.execute(
                text("DELETE FROM procrastinate_jobs WHERE id = :job"), {"job": job_id}
            )
            await session.commit()


async def test_worker_health_notices_a_job_that_never_finishes(db, client: AsyncClient):
    """The heartbeat is fresh and nothing is waiting, but one job has been running
    for forty minutes: it hangs, or its worker died."""
    await ensure_queue_schema()
    await record_heartbeat(db)
    async with db.session() as session:
        job_id = (
            await session.execute(
                text(
                    "INSERT INTO procrastinate_jobs (queue_name, task_name, args) "
                    "VALUES ('default', 'deploy.apply_signature', '{}') RETURNING id"
                )
            )
        ).scalar_one()
        await session.execute(
            text("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = :job"), {"job": job_id}
        )
        await session.execute(
            text(
                "INSERT INTO procrastinate_events (job_id, type, at) "
                "SELECT :job, 'started', now() WHERE NOT EXISTS (SELECT 1 FROM "
                "procrastinate_events WHERE job_id = :job AND type = 'started')"
            ),
            {"job": job_id},
        )
        await session.commit()
    try:
        # Started just now: fine.
        assert (await client.get("/healthz/worker")).json()["status"] == "ok"
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE procrastinate_events SET at = now() - interval '40 minutes' "
                    "WHERE job_id = :job AND type = 'started'"
                ),
                {"job": job_id},
            )
            await session.commit()
        response = await client.get("/healthz/worker")
        body = response.json()
        assert response.status_code == 503 and body["status"] == "stuck"
        assert body["longest_running_job_seconds"] >= 2390
    finally:
        async with db.session() as session:
            await session.execute(
                text("DELETE FROM procrastinate_jobs WHERE id = :job"), {"job": job_id}
            )
            await session.commit()
