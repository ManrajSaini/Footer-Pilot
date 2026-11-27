"""The hourly check that every mailbox holds the signature it should, whatever went
wrong earlier: a run that was never created, or mailbox jobs that were never queued."""

import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient
from sqlalchemy import select

from app.db import Database
from app.google.base import PermanentError
from app.models import (
    ApplyStatus,
    Deployment,
    DeploymentStatus,
    DeploymentTrigger,
    Employee,
    Organization,
    Plan,
)
from app.services import deploy as deploy_service
from app.services.sync import sync_org
from app.tasks import deploy as deploy_tasks
from app.tasks.deploy import deploy_changes_after_sync, enforce_all
from tests.fakes import ScriptedDirectory, ScriptedGmail, gateways, person
from tests.helpers import HTMX, form, sign_in

APPLY = "/app/designer/apply"
PEOPLE = ["admin", "bea", "cal", "dan", "eve"]


@pytest.fixture
def directory() -> ScriptedDirectory:
    return ScriptedDirectory([person(name, job_title="Engineer") for name in PEOPLE])


@pytest.fixture
def mail() -> ScriptedGmail:
    return ScriptedGmail()


@pytest.fixture
async def owner(app: FastAPI, db: Database, make_owner, directory, mail):
    app.state.google = gateways(directory, mail)
    user = await make_owner("admin@acme.test")
    assert (await sync_org(db, app.state.google, app.state.storage, user.org_id)).ok
    return user


@pytest.fixture
async def live(client: AsyncClient, owner, run_jobs, mail) -> dict[str, str]:
    """The default design applied to all five mailboxes."""
    headers = sign_in(client, owner)
    await client.post("/app/designer/start", data={"template": "classic"}, headers=headers)
    response = await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    assert response.status_code == 200, response.text
    await run_jobs()
    assert len(mail.writes) == len(PEOPLE)
    return headers


async def hourly_sync(app: FastAPI, db: Database, org_id) -> None:
    """What the worker's sync job does: read the directory, then follow up."""

    async def follow_up(result) -> None:
        await deploy_changes_after_sync(db, org_id, result.changed_ids)

    assert (await sync_org(db, app.state.google, app.state.storage, org_id, follow_up)).ok


async def runs(db: Database) -> list[Deployment]:
    async with db.session() as session:
        rows = await session.execute(select(Deployment).order_by(Deployment.created_at))
        return list(rows.scalars())


async def organisation(db: Database, org_id) -> Organization:
    async with db.session() as session:
        return await session.get(Organization, org_id)


# --- Work that was lost on the way ------------------------------------------------------


async def test_a_change_whose_follow_up_was_lost_is_applied_by_the_next_sync(
    app, db, owner, live, directory, mail, run_jobs
):
    # Daily re-apply is off: the repair must not depend on it.
    async with db.session() as session:
        (await session.get(Organization, owner.org_id)).daily_enforce = False
        await session.commit()

    directory.replace("g-bea", job_title="Director")

    async def lost(result) -> None:
        raise RuntimeError("the worker stopped between saving and queueing")

    with pytest.raises(RuntimeError):
        await sync_org(db, app.state.google, app.state.storage, owner.org_id, lost)
    await run_jobs()
    assert "Director" not in mail.signature("bea@acme.test")  # saved here, not in Gmail

    # The next sync finds nothing changed in the directory, and repairs it anyway.
    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert "Director" in mail.signature("bea@acme.test")
    # Only that mailbox was written again.
    assert mail.written_to[len(PEOPLE) :] == ["bea@acme.test"]


async def test_a_plan_change_whose_rollout_was_lost_reaches_the_mailboxes(
    app, db, owner, live, mail, run_jobs
):
    assert "Powered by" in mail.signature("cal@acme.test")
    # The plan was saved, and the run that rewrites the signatures never started.
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        organization.plan, organization.paid_seats = Plan.PAID, 10
        await session.commit()

    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    for name in PEOPLE:
        assert "Powered by" not in mail.signature(f"{name}@acme.test"), name


async def test_mailboxes_missed_by_an_interrupted_apply_are_reached(
    app, client, db, owner, directory, mail, run_jobs, monkeypatch
):
    headers = sign_in(client, owner)
    await client.post("/app/designer/start", data={"template": "classic"}, headers=headers)

    # The queue fails after two of the five mailbox jobs.
    real_configure = deploy_tasks.apply_signature_task.configure
    calls = 0

    def flaky(**options):
        nonlocal calls
        calls += 1
        if calls > 2:
            raise RuntimeError("the job queue is unreachable")
        return real_configure(**options)

    monkeypatch.setattr(deploy_tasks.apply_signature_task, "configure", flaky)
    response = await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    # (Not monkeypatch.undo(): that would also undo the test queue's own patches.)
    monkeypatch.setattr(deploy_tasks.apply_signature_task, "configure", real_configure)

    # The admin is taken to the run, which says at once that it stopped.
    run = (await runs(db))[-1]
    assert response.headers["HX-Redirect"] == f"/app/deployments/{run.id}"
    assert run.status == DeploymentStatus.FAILED
    page = (await client.get(f"/app/deployments/{run.id}")).text
    assert "This run stopped before it finished" in page
    # The two jobs that were queued belong to a closed run and write nothing.
    await run_jobs()
    assert mail.writes == []

    # Within the hour every mailbox gets the signature that was made live.
    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert sorted(mail.written_to) == sorted(f"{name}@acme.test" for name in PEOPLE)
    assert (await runs(db))[-1].status == DeploymentStatus.COMPLETED


async def test_a_removal_lost_after_excluding_someone_is_finished(
    app, db, owner, live, mail, run_jobs
):
    # Excluded, but the job that empties their signature never ran.
    async with db.session() as session:
        dan = (
            await session.execute(select(Employee).where(Employee.email == "dan@acme.test"))
        ).scalar_one()
        dan.excluded = True
        await session.commit()
    assert mail.signature("dan@acme.test") != ""

    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert mail.signature("dan@acme.test") == ""


# --- What it must not do ----------------------------------------------------------------


async def test_when_everything_is_in_place_nothing_is_started(app, db, owner, live, mail, run_jobs):
    before = len(await runs(db))
    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert len(await runs(db)) == before
    assert len(mail.writes) == len(PEOPLE)


async def test_a_mailbox_that_failed_is_not_retried_every_hour(
    app, client, db, owner, mail, run_jobs
):
    mail.fail["eve@acme.test"] = PermanentError("Google refused the change (HTTP 403)")
    headers = sign_in(client, owner)
    await client.post("/app/designer/start", data={"template": "classic"}, headers=headers)
    await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    await run_jobs()
    before = len(await runs(db))

    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        assert await deploy_service.out_of_date_ids(session, organization) == set()
    await hourly_sync(app, db, owner.org_id)
    assert len(await runs(db)) == before


async def test_nothing_is_checked_while_a_run_is_still_working(
    app, client, db, owner, live, mail, run_jobs
):
    # "Apply to everyone" is under way: its jobs are queued and have not run.
    await client.post(APPLY, data=form(company_tagline="New"), headers={**live, **HTMX})
    before = len(await runs(db))
    await hourly_sync(app, db, owner.org_id)
    assert len(await runs(db)) == before

    await run_jobs()
    assert "New" in mail.signature("admin@acme.test")


async def test_nothing_is_checked_before_a_signature_is_live(app, db, owner, mail, run_jobs):
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        assert await deploy_service.out_of_date_ids(session, organization) == set()
    await hourly_sync(app, db, owner.org_id)
    assert await runs(db) == [] and mail.writes == []


async def test_people_the_plan_does_not_cover_are_not_touched(
    app, db, owner, live, mail, run_jobs, monkeypatch
):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "free_plan_max_employees", 2)
    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert len(mail.writes) == len(PEOPLE)  # nobody was written again
    async with db.session() as session:
        rows = await session.execute(select(Employee.apply_status))
        assert sorted(rows.scalars()).count(ApplyStatus.OVER_LIMIT) == 3


async def test_daily_re_apply_carries_on_when_one_organisation_fails(
    app, client, db, owner, live, mail, run_jobs, make_owner, monkeypatch
):
    other = await make_owner("admin@globex.test")
    assert (await sync_org(db, app.state.google, app.state.storage, other.org_id)).ok
    other_headers = sign_in(client, other)
    await client.post("/app/designer/start", data={"template": "classic"}, headers=other_headers)
    await client.post(APPLY, data=form(), headers={**other_headers, **HTMX})
    await run_jobs()
    writes = len(mail.writes)

    real = deploy_service.create_deployment

    async def fail_for_acme(session, organization, trigger, **options):
        if organization.id == owner.org_id:
            raise RuntimeError("something is wrong with this one")
        return await real(session, organization, trigger, **options)

    monkeypatch.setattr(deploy_service, "create_deployment", fail_for_acme)
    assert await enforce_all(db) == 2
    await run_jobs()
    # The other organisation's mailboxes were all re-applied.
    assert len(mail.writes) == writes + len(PEOPLE)
    assert (await runs(db))[-1].trigger == DeploymentTrigger.ENFORCE
