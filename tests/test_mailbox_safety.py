"""Before a signature is taken out of a mailbox: is it still this person's mailbox, and
is the signature in it still the one FooterPilot put there? And what Disconnect and
the hourly check guarantee."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient
from sqlalchemy import select, text, update

from app.db import Database
from app.google.base import GoogleUnavailableError, PermanentError, RetryableError
from app.models import (
    ApplyStatus,
    Deployment,
    DeploymentItem,
    DeploymentStatus,
    DeploymentTrigger,
    Employee,
    ItemOutcome,
    Organization,
    OrgStatus,
    Signature,
)
from app.services import deploy as deploy_service
from app.services import offboarding
from app.services.sync import sync_org
from app.tasks import deploy as deploy_tasks
from app.tasks.deploy import deploy_changes_after_sync
from tests.fakes import ScriptedDirectory, ScriptedGmail, gateways, person
from tests.helpers import HTMX, form, sign_in

APPLY = "/app/designer/apply"
REMOVE = "/app/settings/remove-signatures"
PEOPLE = ["admin", "bea", "cal", "dan", "eve"]
OWN = "<p>Bea Stone, written by Bea herself</p>"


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


def squash(value: str) -> str:
    return " ".join(value.split())


async def person_row(db: Database, name: str) -> Employee:
    async with db.session() as session:
        return (
            await session.execute(select(Employee).where(Employee.email == f"{name}@acme.test"))
        ).scalar_one()


async def runs(db: Database) -> list[Deployment]:
    async with db.session() as session:
        rows = await session.execute(select(Deployment).order_by(Deployment.created_at))
        return list(rows.scalars())


async def hourly_sync(app: FastAPI, db: Database, org_id) -> None:
    async def follow_up(result) -> None:
        await deploy_changes_after_sync(db, org_id, result.changed_ids)

    assert (await sync_org(db, app.state.google, app.state.storage, org_id, follow_up)).ok


async def remove_everywhere(client: AsyncClient, headers, run_jobs) -> str:
    """Remove from everyone and let it finish. Returns the run's page."""
    response = await client.post(REMOVE, headers=headers)
    await run_jobs()
    return response.headers["location"]


async def items_of(db: Database, run: Deployment) -> list[DeploymentItem]:
    async with db.session() as session:
        rows = await session.execute(
            select(DeploymentItem).where(DeploymentItem.deployment_id == run.id)
        )
        return list(rows.scalars())


async def set_row(db: Database, name: str, **values) -> None:
    async with db.session() as session:
        await session.execute(
            update(Employee).where(Employee.email == f"{name}@acme.test").values(**values)
        )
        await session.commit()


async def exclude(client: AsyncClient, db: Database, headers, name: str) -> None:
    row = await person_row(db, name)
    await client.post(
        f"/app/employees/{row.id}/excluded", data={"excluded": "true"}, headers=headers
    )


# --- A signature the person has changed is theirs ---------------------------------------


async def test_applying_records_what_gmail_then_holds(db, owner, live, mail):
    bea = await person_row(db, "bea")
    assert bea.mailbox_hash == deploy_service.signature_hash(mail.signature("bea@acme.test"))
    assert "bea@acme.test" in mail.reads  # read back straight after the write


async def test_removal_leaves_a_signature_the_person_changed(
    client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)  # Bea replaced the company signature with her own
    writes = len(mail.writes)

    response = await client.post(REMOVE, headers=live)
    progress = response.headers["location"]
    await run_jobs()

    # Everyone else is emptied. Bea's mailbox is not written to at all.
    assert sorted(mail.written_to[writes:]) == sorted(
        f"{name}@acme.test" for name in PEOPLE if name != "bea"
    )
    assert mail.signature("bea@acme.test") == OWN
    bea = await person_row(db, "bea")
    assert bea.apply_status == ApplyStatus.SKIPPED and "left as it is" in bea.apply_error

    run = (await runs(db))[-1]
    assert (run.status, run.succeeded, run.skipped, run.failed) == (
        DeploymentStatus.COMPLETED,
        len(PEOPLE) - 1,
        1,
        0,
    )
    page = squash((await client.get(progress)).text)
    assert "Mailboxes that still have a signature" in page and "Left alone" in page
    assert "bea@acme.test" in page and "Remove from this one as well" in page
    settings = squash((await client.get("/app/settings")).text)
    assert "In 1 of them the person has since changed it" in settings


async def test_the_admin_can_choose_to_remove_it_regardless(
    client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)
    progress = await remove_everywhere(client, live, run_jobs)

    response = await client.post(f"{progress}/remove-left-alone", headers={**live, **HTMX})
    assert response.status_code == 200 and "HX-Redirect" in response.headers
    await run_jobs()
    assert mail.signature("bea@acme.test") == ""
    assert (await person_row(db, "bea")).applied_hash is None
    assert "No mailbox has the FooterPilot signature." in squash(
        (await client.get("/app/settings")).text
    )


async def test_a_signature_that_could_not_be_read_back_is_not_guessed_at(
    client, db, owner, mail, run_jobs
):
    # Reading back fails when the signature is applied, so there is nothing to compare.
    mail.fail_reading["cal@acme.test"] = RetryableError("HTTP 503")
    headers = sign_in(client, owner)
    await client.post("/app/designer/start", data={"template": "classic"}, headers=headers)
    await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    await run_jobs()
    cal = await person_row(db, "cal")
    assert (cal.apply_status, cal.mailbox_hash) == (ApplyStatus.APPLIED, None)

    del mail.fail_reading["cal@acme.test"]
    await client.post(REMOVE, headers=headers)
    await run_jobs()
    # Cannot be identified as ours, so it is left for the admin to decide.
    assert mail.signature("cal@acme.test") != ""
    assert (await person_row(db, "cal")).apply_status == ApplyStatus.SKIPPED


async def test_a_mailbox_the_person_already_emptied_needs_no_write(
    client, db, owner, live, mail, run_jobs
):
    mail.edit("dan@acme.test", "")
    writes = mail.written_to.count("dan@acme.test")
    await client.post(REMOVE, headers=live)
    await run_jobs()
    assert mail.written_to.count("dan@acme.test") == writes
    assert (await person_row(db, "dan")).applied_hash is None
    assert (await runs(db))[-1].succeeded == len(PEOPLE)


async def test_excluding_someone_leaves_a_signature_they_changed(
    client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)
    writes = len(mail.writes)
    await exclude(client, db, live, "bea")
    await run_jobs()

    assert len(mail.writes) == writes and mail.signature("bea@acme.test") == OWN
    bea = await person_row(db, "bea")
    # Still on record as holding a signature, so the admin can see it and decide.
    assert bea.applied_hash is not None and bea.apply_status == ApplyStatus.SKIPPED
    rows = (await client.get("/app/employees/rows")).text
    assert "Left as it is" in rows and "Remove anyway" in rows

    # Unchanged, the company signature is removed as before.
    await exclude(client, db, live, "cal")
    await run_jobs()
    assert mail.signature("cal@acme.test") == ""


# --- An address that has changed hands since the last sync -----------------------------


async def test_removal_asks_google_who_holds_the_address_now(
    client, db, owner, live, directory, mail, run_jobs
):
    # Since the last sync, Dan left and his address was given to a newcomer. Our
    # copy of the directory still shows Dan.
    directory.users = [
        replace(user, id="g-newcomer") if user.email == "dan@acme.test" else user
        for user in directory.users
    ]
    writes = mail.written_to.count("dan@acme.test")

    await client.post(REMOVE, headers=live)
    await run_jobs()
    assert "dan@acme.test" in directory.lookups
    assert mail.written_to.count("dan@acme.test") == writes  # the newcomer's mailbox is untouched
    assert mail.signature("dan@acme.test") != ""
    # Dan's old record is simply closed.
    assert (await person_row(db, "dan")).applied_hash is None
    assert (await runs(db))[-1].status == DeploymentStatus.COMPLETED


async def test_excluding_asks_google_who_holds_the_address_now(
    client, db, owner, live, directory, mail, run_jobs
):
    directory.remove("g-dan")  # nobody has the address any more
    writes = len(mail.writes)
    await exclude(client, db, live, "dan")
    await run_jobs()
    assert len(mail.writes) == writes


async def test_when_google_cannot_say_who_holds_the_address_nothing_is_written(
    app, db, owner, live, directory, mail
):
    dan = await person_row(db, "dan")
    async with db.session() as session:
        run = Deployment(
            org_id=owner.org_id, trigger=DeploymentTrigger.REMOVE, total=1, status="running"
        )
        session.add(run)
        await session.flush()
        session.add(
            DeploymentItem(
                deployment_id=run.id, employee_id=dan.id, expected_applied_at=dan.applied_at
            )
        )
        await session.commit()
    directory.error = GoogleUnavailableError("the directory is unreachable")
    writes = len(mail.writes)

    with pytest.raises(RetryableError):  # the queue tries again
        await deploy_service.remove_signature(db, app.state.google, dan.id, run.id)
    outcome = await deploy_service.remove_signature(
        db, app.state.google, dan.id, run.id, final_attempt=True
    )
    assert outcome.status == ApplyStatus.FAILED and len(mail.writes) == writes
    assert (await person_row(db, "dan")).applied_hash is not None


# --- Disconnect waits for writes that are under way --------------------------------------


async def test_disconnect_returns_only_after_a_write_in_progress_has_finished(db, owner, live):
    async def disconnect() -> bool:
        async with db.session() as session:
            organization = await session.get(Organization, owner.org_id)
            return await offboarding.disconnect(session, organization)

    # A mailbox job is past its connection check and is talking to Gmail.
    async with db.session() as writing:
        assert await deploy_service._begin_write(writing, owner.org_id) is not None
        pending = asyncio.create_task(disconnect())
        await asyncio.sleep(0.4)
        assert not pending.done()  # Disconnect is waiting for it

        # A job that reaches its connection check now also waits, behind Disconnect.
        async def late_job():
            async with db.session() as session:
                return await deploy_service._begin_write(session, owner.org_id)

        late = asyncio.create_task(late_job())
        await asyncio.sleep(0.2)
        assert not late.done()
        await writing.commit()  # the write finishes

    assert await pending is True
    # ... and finds the organisation disconnected: it writes nothing.
    assert await late is None
    async with db.session() as session:
        assert (await session.get(Organization, owner.org_id)).status == OrgStatus.DISCONNECTED


async def test_disconnect_does_not_wait_for_ever(db, owner, live, monkeypatch):
    monkeypatch.setattr(deploy_service, "DRAIN_TIMEOUT_SECONDS", 1)
    async with db.session() as stuck:
        await deploy_service._begin_write(stuck, owner.org_id)
        async with db.session() as session:
            organization = await session.get(Organization, owner.org_id)
            started = datetime.now(UTC)
            drained = await offboarding.disconnect(session, organization)
        assert drained is False
        assert datetime.now(UTC) - started < timedelta(seconds=10)
        await stuck.rollback()
    # New work is stopped all the same.
    async with db.session() as session:
        assert (await session.get(Organization, owner.org_id)).status == OrgStatus.DISCONNECTED
        assert await deploy_service._begin_write(session, owner.org_id) is None


async def test_the_dashboard_says_which_of_the_two_happened(client, owner, live):
    response = await client.post("/app/settings/disconnect", headers=live)
    assert response.headers["location"] == "/app?disconnected=stopped"
    assert (
        "no mailbox will be changed from now on"
        in (await client.get("/app?disconnected=stopped")).text
    )
    finishing = squash((await client.get("/app?disconnected=finishing")).text)
    assert "may still finish in the next minute" in finishing
    plain = (await client.get("/app")).text
    assert "no mailbox will be changed" not in plain and "may still finish" not in plain


async def test_the_write_lock_is_not_the_billing_lock(db, owner):
    """Holding one must not block the other: they guard different things."""
    async with db.session() as first, db.session() as second:
        await deploy_service.lock_out_writes(first, owner.org_id)
        await second.execute(text("SELECT set_config('lock_timeout', '500ms', true)"))
        from app.services import billing as billing_service

        await billing_service._lock(second, owner.org_id)  # does not wait


# --- The hourly check after a failure, and after a lost removal ----------------------------


async def test_a_failed_mailbox_gets_a_new_design_even_if_the_follow_up_was_lost(
    app, client, db, owner, mail, run_jobs
):
    mail.fail["eve@acme.test"] = [PermanentError("Google refused the change (HTTP 403)")]
    headers = sign_in(client, owner)
    await client.post("/app/designer/start", data={"template": "classic"}, headers=headers)
    await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    await run_jobs()
    assert (await person_row(db, "eve")).apply_status == ApplyStatus.FAILED

    # Nothing changed: the failed mailbox is not tried again hour after hour.
    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert "eve@acme.test" not in mail.written_to

    # A new design goes live, and the run that should deliver it never starts. Daily
    # re-apply is off.
    async with db.session() as session:
        signature = (await session.execute(select(Signature))).scalar_one()
        signature.published_design = {
            **signature.published_design,
            "company": {**signature.published_design["company"], "tagline": "Now with a tagline"},
        }
        (await session.get(Organization, owner.org_id)).daily_enforce = False
        await session.commit()

    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert "Now with a tagline" in mail.signature("eve@acme.test")
    assert (await person_row(db, "eve")).apply_status == ApplyStatus.APPLIED


async def test_a_removal_whose_jobs_were_lost_is_finished_by_the_hourly_check(
    app, client, db, owner, live, mail, run_jobs, monkeypatch
):
    real_configure = deploy_tasks.remove_signature_task.configure
    calls = 0

    def flaky(**options):
        nonlocal calls
        calls += 1
        if calls > 2:
            raise RuntimeError("the job queue is unreachable")
        return real_configure(**options)

    monkeypatch.setattr(deploy_tasks.remove_signature_task, "configure", flaky)
    await client.post(REMOVE, headers={**live, **HTMX})
    monkeypatch.setattr(deploy_tasks.remove_signature_task, "configure", real_configure)
    await run_jobs()  # the two jobs that were queued belong to a closed run
    assert all(mail.signature(f"{name}@acme.test") != "" for name in PEOPLE)

    # The admin meanwhile tries the draft on their own mailbox.
    await client.post("/app/designer/apply-test", data=form(), headers={**live, **HTMX})

    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    run = (await runs(db))[-1]
    assert (run.trigger, run.status) == (DeploymentTrigger.REMOVE, DeploymentStatus.COMPLETED)
    for name in PEOPLE[1:]:
        assert mail.signature(f"{name}@acme.test") == "", name
    # Written after the removal was asked for, so it is not the removal's to undo.
    assert mail.signature("admin@acme.test") != ""

    # With nothing left to do, the next hour starts nothing.
    before = len(await runs(db))
    await hourly_sync(app, db, owner.org_id)
    assert len(await runs(db)) == before


# --- An override is for the mailboxes the admin was shown, and no others -----------------

APPLY_TEST = "/app/designer/apply-test"


async def test_the_override_touches_only_the_mailboxes_that_run_left_alone(
    client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)
    mail.fail["dan@acme.test"] = PermanentError("HTTP 400")  # Dan's cannot be removed
    progress = await remove_everywhere(client, live, run_jobs)
    del mail.fail["dan@acme.test"]
    # The admin tries the draft on their own mailbox: a signature from after the removal.
    await client.post(APPLY_TEST, data=form(), headers={**live, **HTMX})
    assert mail.signature("admin@acme.test") != "" and mail.signature("dan@acme.test") != ""

    page = squash((await client.get(progress)).text)
    assert "Remove from this one as well" in page
    assert "the 1 mailbox listed as left alone" in page and "Try again" in page
    writes = len(mail.writes)
    response = await client.post(f"{progress}/remove-left-alone", headers={**live, **HTMX})
    assert response.status_code == 200
    await run_jobs()

    # Bea's, which the admin confirmed. Not Dan's (it failed), and not the admin's own.
    assert mail.written_to[writes:] == ["bea@acme.test"]
    assert mail.signature("bea@acme.test") == ""
    assert mail.signature("admin@acme.test") != "" and mail.signature("dan@acme.test") != ""
    override = (await runs(db))[-1]
    assert (override.trigger, override.total, override.succeeded) == (
        DeploymentTrigger.REMOVE,
        1,
        1,
    )
    assert [(item.forced, item.outcome) for item in await items_of(db, override)] == [
        (True, ItemOutcome.REMOVED)
    ]

    # Nothing is left to override.
    assert "as well" not in squash((await client.get(progress)).text)
    again = await client.post(f"{progress}/remove-left-alone", headers={**live, **HTMX})
    assert again.status_code == 409 and len(mail.writes) == writes + 1


async def test_removing_from_everyone_never_overrides_whatever_the_request_says(
    client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)
    await remove_everywhere(client, live, run_jobs)
    await client.post(REMOVE, data={"force": "1"}, headers={**live, **HTMX})
    await run_jobs()
    assert mail.signature("bea@acme.test") == OWN


async def test_an_override_only_works_from_a_removal_of_this_organisation(
    client, db, owner, live, mail, run_jobs, make_owner
):
    mail.edit("bea@acme.test", OWN)
    progress = await remove_everywhere(client, live, run_jobs)
    apply_run = (await runs(db))[0]
    assert apply_run.trigger == DeploymentTrigger.MANUAL
    response = await client.post(
        f"/app/deployments/{apply_run.id}/remove-left-alone", headers={**live, **HTMX}
    )
    assert response.status_code == 404

    stranger = sign_in(client, await make_owner("admin@other.test"))
    response = await client.post(f"{progress}/remove-left-alone", headers={**stranger, **HTMX})
    assert response.status_code == 404
    assert mail.signature("bea@acme.test") == OWN


async def test_an_override_does_not_reach_a_mailbox_that_was_written_since(
    client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)
    mail.edit("cal@acme.test", OWN)
    progress = await remove_everywhere(client, live, run_jobs)
    await client.post(f"{progress}/remove-left-alone", headers={**live, **HTMX})  # queued
    # Before its jobs run, Cal stops being "left alone": the signature was applied again.
    await set_row(db, "cal", apply_status=ApplyStatus.APPLIED, apply_error=None)
    writes = len(mail.writes)
    await run_jobs()

    assert mail.written_to[writes:] == ["bea@acme.test"]
    assert mail.signature("cal@acme.test") == OWN
    run = (await runs(db))[-1]
    assert (run.status, run.succeeded, run.skipped) == (DeploymentStatus.COMPLETED, 1, 1)


async def test_a_removal_job_only_acts_on_its_runs_own_list_and_only_once(
    app, db, owner, live, mail
):
    cal, dan = await person_row(db, "cal"), await person_row(db, "dan")
    async with db.session() as session:
        run = Deployment(
            org_id=owner.org_id, trigger=DeploymentTrigger.REMOVE, total=1, status="running"
        )
        session.add(run)
        await session.flush()
        session.add(
            DeploymentItem(
                deployment_id=run.id, employee_id=dan.id, expected_applied_at=dan.applied_at
            )
        )
        await session.commit()
    writes = len(mail.writes)

    # Cal is not on the list: a job for Cal carrying this run's id does nothing.
    outcome = await deploy_service.remove_signature(db, app.state.google, cal.id, run.id)
    assert outcome.status is None and len(mail.writes) == writes
    assert (await person_row(db, "cal")).applied_hash is not None

    outcome = await deploy_service.remove_signature(db, app.state.google, dan.id, run.id)
    assert outcome.wrote and mail.signature("dan@acme.test") == ""
    # The same job delivered twice does not count twice.
    outcome = await deploy_service.remove_signature(db, app.state.google, dan.id, run.id)
    assert outcome.status is None
    assert (await runs(db))[-1].succeeded == 1


async def test_a_failed_override_can_be_confirmed_again(client, db, owner, live, mail, run_jobs):
    mail.edit("bea@acme.test", OWN)
    progress = await remove_everywhere(client, live, run_jobs)
    mail.fail["bea@acme.test"] = PermanentError("HTTP 400")
    response = await client.post(f"{progress}/remove-left-alone", headers={**live, **HTMX})
    second = response.headers["HX-Redirect"]
    await run_jobs()

    assert mail.signature("bea@acme.test") == OWN
    assert deploy_service.is_left_alone(await person_row(db, "bea"))
    page = squash((await client.get(second)).text)
    # Not something "Try again" repeats by itself: it is confirmed again.
    assert "Failed" in page and "Remove from this one as well" in page
    assert "Try again" not in page

    del mail.fail["bea@acme.test"]
    await client.post(f"{second}/remove-left-alone", headers={**live, **HTMX})
    await run_jobs()
    assert mail.signature("bea@acme.test") == ""


# --- What a removal did not reach is told from its own list --------------------------------


async def _lose_the_jobs_of_a_removal(client, headers, monkeypatch) -> None:
    real_configure = deploy_tasks.remove_signature_task.configure

    def unreachable(**options):
        raise RuntimeError("the job queue is unreachable")

    monkeypatch.setattr(deploy_tasks.remove_signature_task, "configure", unreachable)
    await client.post(REMOVE, headers={**headers, **HTMX})
    monkeypatch.setattr(deploy_tasks.remove_signature_task, "configure", real_configure)


async def test_a_lost_removal_is_finished_even_where_an_earlier_apply_had_failed(
    app, client, db, owner, live, mail, run_jobs, monkeypatch
):
    # Dan has the signature, and a later attempt to update it failed. His latest
    # status is "failed", and it is about applying, not about this removal.
    await set_row(db, "dan", apply_status=ApplyStatus.FAILED, apply_error="HTTP 400")
    await _lose_the_jobs_of_a_removal(client, live, monkeypatch)
    assert all(mail.signature(f"{name}@acme.test") != "" for name in PEOPLE)

    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    for name in PEOPLE:
        assert mail.signature(f"{name}@acme.test") == "", name
    lost, resumed = (await runs(db))[-2:]
    assert {item.outcome for item in await items_of(db, lost)} == {ItemOutcome.SUPERSEDED}
    assert {item.outcome for item in await items_of(db, resumed)} == {ItemOutcome.REMOVED}


async def test_what_a_removal_failed_on_or_left_alone_is_not_repeated_every_hour(
    app, client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)
    mail.fail["dan@acme.test"] = PermanentError("HTTP 400")
    await remove_everywhere(client, live, run_jobs)
    before, writes = len(await runs(db)), len(mail.writes)

    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    # Those two are the admin's to decide about.
    assert len(await runs(db)) == before and len(mail.writes) == writes


async def test_applying_again_drops_what_a_removal_never_reached(
    app, client, db, owner, live, mail, run_jobs, monkeypatch
):
    await _lose_the_jobs_of_a_removal(client, live, monkeypatch)
    lost = (await runs(db))[-1]
    assert {item.outcome for item in await items_of(db, lost)} == {ItemOutcome.PENDING}

    response = await client.post(APPLY, data=form(), headers={**live, **HTMX})
    assert response.status_code == 200
    await run_jobs()
    assert {item.outcome for item in await items_of(db, lost)} == {ItemOutcome.SUPERSEDED}
    before = len(await runs(db))
    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert len(await runs(db)) == before
    assert all(mail.signature(f"{name}@acme.test") != "" for name in PEOPLE)


# --- An excluded person whose signature was left in place ----------------------------------


async def test_a_signature_left_in_place_is_not_looked_at_again_every_hour(
    app, client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)
    await exclude(client, db, live, "bea")
    await run_jobs()
    reads = mail.reads.count("bea@acme.test")

    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert mail.reads.count("bea@acme.test") == reads
    assert mail.signature("bea@acme.test") == OWN


async def test_the_admin_can_remove_an_excluded_persons_changed_signature(
    client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)
    await exclude(client, db, live, "bea")
    await run_jobs()
    bea, cal = await person_row(db, "bea"), await person_row(db, "cal")

    # Only for someone in exactly that state.
    refused = await client.post(f"/app/employees/{cal.id}/remove-signature", headers=live)
    assert refused.status_code == 409

    writes = len(mail.writes)
    response = await client.post(
        f"/app/employees/{bea.id}/remove-signature", headers={**live, **HTMX}
    )
    assert response.status_code == 200 and "Removing it now" in response.text
    await run_jobs()
    assert mail.written_to[writes:] == ["bea@acme.test"]
    assert mail.signature("bea@acme.test") == ""
    assert (await person_row(db, "bea")).applied_hash is None
    assert "Remove anyway" not in (await client.get("/app/employees/rows")).text


async def test_including_them_again_before_the_override_runs_cancels_it(
    client, db, owner, live, mail, run_jobs, job_queue
):
    mail.edit("bea@acme.test", OWN)
    await exclude(client, db, live, "bea")
    await run_jobs()
    bea = await person_row(db, "bea")
    await client.post(f"/app/employees/{bea.id}/remove-signature", headers={**live, **HTMX})
    # Included again before the job runs: the override must not empty the mailbox.
    await set_row(db, "bea", excluded=False)
    writes = len(mail.writes)
    await run_jobs()
    assert len(mail.writes) == writes and mail.signature("bea@acme.test") == OWN


async def test_a_lost_exclusion_is_finished_even_where_an_earlier_apply_had_failed(
    app, client, db, owner, live, mail, run_jobs, job_queue
):
    await set_row(db, "cal", apply_status=ApplyStatus.FAILED, apply_error="HTTP 400")
    await exclude(client, db, live, "cal")
    job_queue.reset()  # the job that would have removed it is lost
    assert mail.signature("cal@acme.test") != ""

    await hourly_sync(app, db, owner.org_id)
    await run_jobs()
    assert mail.signature("cal@acme.test") == ""
    assert (await person_row(db, "cal")).applied_hash is None


# --- "Apply to me only" is behind the same guard as every other write -----------------------


async def test_apply_to_me_writes_nothing_once_disconnect_has_said_writes_stopped(
    client, db, owner, live, mail, monkeypatch
):
    """The request is let in while the domain is connected. Before it reaches Gmail,
    Disconnect runs from start to finish and reports that writes have stopped."""
    genuine = deploy_service.ensure_tracked_links
    reported: list[bool] = []

    async def disconnect_meanwhile(session, organization, design):
        await genuine(session, organization, design)
        async with db.session() as other:
            reported.append(
                await offboarding.disconnect(other, await other.get(Organization, owner.org_id))
            )

    monkeypatch.setattr(deploy_service, "ensure_tracked_links", disconnect_meanwhile)
    writes = len(mail.writes)
    response = await client.post(APPLY_TEST, data=form(), headers={**live, **HTMX})

    assert reported == [True]  # Disconnect said: stopped
    assert len(mail.writes) == writes
    assert response.headers["HX-Redirect"] == "/app"
    test_run = (await runs(db))[-1]
    assert (test_run.trigger, test_run.status) == (
        DeploymentTrigger.TEST,
        DeploymentStatus.FAILED,
    )


async def test_apply_to_me_waits_for_a_disconnect_that_is_under_way(client, db, owner, live, mail):
    writes = len(mail.writes)
    async with db.session() as disconnecting:
        assert await deploy_service.lock_out_writes(disconnecting, owner.org_id)
        request = asyncio.create_task(
            client.post(APPLY_TEST, data=form(), headers={**live, **HTMX})
        )
        await asyncio.sleep(0.6)
        assert not request.done() and len(mail.writes) == writes  # held at the guard
        organization = await disconnecting.get(Organization, owner.org_id)
        organization.status = OrgStatus.DISCONNECTED
        await disconnecting.commit()

    response = await request
    assert len(mail.writes) == writes and response.headers["HX-Redirect"] == "/app"


async def test_apply_to_me_still_works_while_connected(client, db, owner, live, mail):
    writes = len(mail.writes)
    response = await client.post(APPLY_TEST, data=form(), headers={**live, **HTMX})
    assert "Applied to admin@acme.test only" in response.text
    assert mail.written_to[writes:] == ["admin@acme.test"]


# --- "Try again" is for what that run failed on or did not reach, and nothing else ----------


async def signature_of(db: Database, org_id) -> Signature:
    async with db.session() as session:
        return (
            await session.execute(select(Signature).where(Signature.org_id == org_id))
        ).scalar_one()


async def test_try_again_goes_only_to_what_that_run_failed_on(
    client, db, owner, live, mail, run_jobs
):
    mail.edit("bea@acme.test", OWN)
    mail.fail["dan@acme.test"] = PermanentError("HTTP 400")
    progress = await remove_everywhere(client, live, run_jobs)
    # A signature from after the removal: the admin tries the draft on themselves.
    await client.post(APPLY_TEST, data=form(), headers={**live, **HTMX})
    del mail.fail["dan@acme.test"]
    before = await signature_of(db, owner.org_id)

    page = squash((await client.get(progress)).text)
    assert f'hx-post="{progress}/retry-removal"' in page
    writes = len(mail.writes)
    response = await client.post(f"{progress}/retry-removal", headers={**live, **HTMX})
    assert response.status_code == 200
    await run_jobs()

    # Dan's, and nobody else's: not Bea's changed one, not the admin's new one.
    assert mail.written_to[writes:] == ["dan@acme.test"]
    assert mail.signature("bea@acme.test") == OWN and mail.signature("admin@acme.test") != ""
    retry = (await runs(db))[-1]
    assert (retry.trigger, retry.total, retry.succeeded) == (DeploymentTrigger.REMOVE, 1, 1)
    assert [(item.forced, item.outcome) for item in await items_of(db, retry)] == [
        (False, ItemOutcome.REMOVED)
    ]
    after = await signature_of(db, owner.org_id)
    assert after.removal_requested_at == before.removal_requested_at

    # Nothing is left to retry.
    again = await client.post(f"{progress}/retry-removal", headers={**live, **HTMX})
    assert again.status_code == 409 and len(mail.writes) == writes + 1


async def test_try_again_on_an_old_removal_leaves_a_design_that_is_live_again_alone(
    client, db, owner, live, mail, run_jobs
):
    """The case the general removal got wrong: it would have switched the live
    signature off and emptied every mailbox."""
    mail.fail["dan@acme.test"] = PermanentError("HTTP 400")
    progress = await remove_everywhere(client, live, run_jobs)
    # Dan is excluded (his signature still cannot be removed), and the signature
    # is applied to everyone else again.
    await exclude(client, db, live, "dan")
    await run_jobs()
    response = await client.post(APPLY, data=form(), headers={**live, **HTMX})
    assert response.status_code == 200
    await run_jobs()
    del mail.fail["dan@acme.test"]
    assert (await signature_of(db, owner.org_id)).published_design is not None

    writes = len(mail.writes)
    response = await client.post(f"{progress}/retry-removal", headers={**live, **HTMX})
    assert response.status_code == 200
    await run_jobs()

    assert mail.written_to[writes:] == ["dan@acme.test"] and mail.signature("dan@acme.test") == ""
    live_design = await signature_of(db, owner.org_id)
    assert live_design.published_design is not None and live_design.removal_requested_at is None
    for name in ("admin", "bea", "cal", "eve"):
        assert mail.signature(f"{name}@acme.test") != "", name


async def test_try_again_only_works_from_a_removal_of_this_organisation(
    client, db, owner, live, mail, run_jobs, make_owner
):
    mail.fail["dan@acme.test"] = PermanentError("HTTP 400")
    progress = await remove_everywhere(client, live, run_jobs)
    apply_run = (await runs(db))[0]
    response = await client.post(
        f"/app/deployments/{apply_run.id}/retry-removal", headers={**live, **HTMX}
    )
    assert response.status_code == 404
    stranger = sign_in(client, await make_owner("admin@other.test"))
    response = await client.post(f"{progress}/retry-removal", headers={**stranger, **HTMX})
    assert response.status_code == 404


async def test_a_confirmation_does_not_carry_over_to_a_later_change(
    client, db, owner, live, mail, run_jobs
):
    """Bea's changed signature is left alone by a removal. The signature is applied
    again, Bea changes it again, and a second removal leaves that alone. The first
    removal's page must not offer to remove what Bea has now."""
    mail.edit("bea@acme.test", OWN)
    first = await remove_everywhere(client, live, run_jobs)
    assert "as well" in squash((await client.get(first)).text)

    await client.post(APPLY, data=form(), headers={**live, **HTMX})
    await run_jobs()
    assert mail.signature("bea@acme.test") != OWN
    mail.edit("bea@acme.test", "<p>Bea, a second time</p>")
    second = await remove_everywhere(client, live, run_jobs)
    assert deploy_service.is_left_alone(await person_row(db, "bea"))

    # The state is the same as before, but it is not the one the first run recorded.
    assert "as well" not in squash((await client.get(first)).text)
    stale = await client.post(f"{first}/remove-left-alone", headers={**live, **HTMX})
    assert stale.status_code == 409
    assert mail.signature("bea@acme.test") == "<p>Bea, a second time</p>"

    # The run that did record it offers the override.
    assert "as well" in squash((await client.get(second)).text)
    await client.post(f"{second}/remove-left-alone", headers={**live, **HTMX})
    await run_jobs()
    assert mail.signature("bea@acme.test") == ""


async def test_a_removal_job_from_before_the_upgrade_does_nothing(
    app, client, db, owner, live, mail, run_jobs
):
    """Jobs queued by an earlier version carry a `force` argument and belong to a
    run that has no list. They must run without error and without writing."""
    dan = await person_row(db, "dan")
    async with db.session() as session:
        run = Deployment(
            org_id=owner.org_id, trigger=DeploymentTrigger.REMOVE, total=1, status="running"
        )
        session.add(run)
        await session.commit()
    writes = len(mail.writes)
    await deploy_tasks.remove_signature_task.defer_async(
        employee_id=str(dan.id), deployment_id=str(run.id), force=True
    )
    await run_jobs()
    assert len(mail.writes) == writes and mail.signature("dan@acme.test") != ""


# --- A mailbox counts once per run, however often its job is delivered ----------------------


async def _queued_apply(client, db, headers) -> Deployment:
    """A new design applied to everyone, with the mailbox jobs still in the queue."""
    response = await client.post(
        APPLY, data=form(primary_color="#0f766e"), headers={**headers, **HTMX}
    )
    assert response.status_code == 200, response.text
    return (await runs(db))[-1]


async def test_an_apply_job_delivered_again_counts_and_writes_once(
    app, client, db, owner, live, mail, run_jobs
):
    run = await _queued_apply(client, db, live)
    bea = await person_row(db, "bea")
    writes = len(mail.writes)

    # The worker died after saving Bea's result and before the queue knew, so the
    # job is delivered again (several times, to make the point).
    first = await deploy_service.apply_signature(db, app.state.google, bea.id, run.id)
    assert first.status == ApplyStatus.APPLIED and first.wrote
    for _ in range(len(PEOPLE)):
        again = await deploy_service.apply_signature(db, app.state.google, bea.id, run.id)
        assert again.status is None
    assert mail.written_to[writes:] == ["bea@acme.test"]

    run = (await runs(db))[-1]
    # Counted once, and the run is still open for everybody else.
    assert (run.succeeded, run.status) == (1, DeploymentStatus.RUNNING)

    await run_jobs()
    run = (await runs(db))[-1]
    assert (run.status, run.succeeded, run.failed, run.skipped) == (
        DeploymentStatus.COMPLETED,
        len(PEOPLE),
        0,
        0,
    )
    # Every mailbox got the new design: nobody was skipped by a run that closed early.
    assert sorted(mail.written_to[writes:]) == sorted(f"{name}@acme.test" for name in PEOPLE)
    assert {item.outcome for item in await items_of(db, run)} == {ItemOutcome.APPLIED}


async def test_a_job_that_had_nothing_to_write_also_counts_once(
    app, client, db, owner, live, mail, run_jobs
):
    # The same design again: every mailbox already holds it, so nothing is written.
    response = await client.post(APPLY, data=form(), headers={**live, **HTMX})
    assert response.status_code == 200
    run = (await runs(db))[-1]
    bea = await person_row(db, "bea")
    writes = len(mail.writes)
    for _ in range(3):
        await deploy_service.apply_signature(db, app.state.google, bea.id, run.id)
    run = (await runs(db))[-1]
    assert (run.succeeded, run.status) == (1, DeploymentStatus.RUNNING)
    await run_jobs()
    run = (await runs(db))[-1]
    assert (run.status, run.succeeded) == (DeploymentStatus.COMPLETED, len(PEOPLE))
    # The others are rewritten by their own jobs ("Apply to everyone" always writes).
    # Bea's job, delivered once more by the queue, finds her already counted.
    assert sorted(mail.written_to[writes:]) == sorted(
        f"{name}@acme.test" for name in PEOPLE if name != "bea"
    )


async def test_an_apply_job_for_a_mailbox_not_on_the_runs_list_does_nothing(
    app, client, db, owner, live, mail, run_jobs
):
    await exclude(client, db, live, "eve")
    await run_jobs()
    run = await _queued_apply(client, db, live)  # Eve is excluded: not on this run's list
    await set_row(db, "eve", excluded=False)
    eve = await person_row(db, "eve")
    writes = len(mail.writes)
    outcome = await deploy_service.apply_signature(db, app.state.google, eve.id, run.id)
    assert outcome.status is None and len(mail.writes) == writes
    assert (await runs(db))[-1].succeeded == 0


async def test_apply_to_me_is_counted(client, db, owner, live, mail):
    await client.post(APPLY_TEST, data=form(), headers={**live, **HTMX})
    run = (await runs(db))[-1]
    assert (run.trigger, run.status, run.succeeded) == (
        DeploymentTrigger.TEST,
        DeploymentStatus.COMPLETED,
        1,
    )


async def test_old_lists_of_apply_runs_are_deleted_and_removal_lists_are_kept(
    client, db, owner, live, mail, run_jobs
):
    await remove_everywhere(client, live, run_jobs)
    apply_run, removal = (await runs(db))[0], (await runs(db))[-1]
    assert len(await items_of(db, apply_run)) == len(PEOPLE)

    async with db.session() as session:
        assert await deploy_service.prune_run_lists(session) == 0  # nothing is old yet
        await session.execute(
            update(Deployment).values(created_at=datetime.now(UTC) - timedelta(days=8))
        )
        await session.commit()
        assert await deploy_service.prune_run_lists(session) == len(PEOPLE)
    assert await items_of(db, apply_run) == []
    assert len(await items_of(db, removal)) == len(PEOPLE)


# --- A removal is for the signature that was there when it was asked for ---------------------


def removals(all_runs: list[Deployment]) -> list[Deployment]:
    return [run for run in all_runs if run.trigger == DeploymentTrigger.REMOVE]


async def test_try_again_leaves_a_signature_that_was_applied_after_it_was_asked_for(
    client, db, owner, live, mail, run_jobs
):
    """ "Try again" is queued for the admin's own mailbox. Before that job runs, the
    admin applies the draft to themselves. The job must leave the newer signature:
    nobody asked for that one to be removed."""
    mail.fail["admin@acme.test"] = PermanentError("HTTP 400")
    progress = await remove_everywhere(client, live, run_jobs)
    del mail.fail["admin@acme.test"]

    response = await client.post(f"{progress}/retry-removal", headers={**live, **HTMX})
    assert response.status_code == 200  # queued; the job has not run
    response = await client.post(APPLY_TEST, data=form(), headers={**live, **HTMX})
    assert "Applied to admin@acme.test only" in response.text
    newer = mail.signature("admin@acme.test")
    writes = len(mail.writes)

    await run_jobs()
    assert len(mail.writes) == writes and mail.signature("admin@acme.test") == newer
    retry = removals(await runs(db))[-1]
    assert (retry.status, retry.succeeded, retry.skipped) == (DeploymentStatus.COMPLETED, 0, 1)
    assert [item.outcome for item in await items_of(db, retry)] == [ItemOutcome.SUPERSEDED]
    admin = await person_row(db, "admin")
    assert admin.applied_hash is not None and admin.apply_status == ApplyStatus.APPLIED
    # And the old run no longer offers it: what it failed on is not what is there now.
    again = await client.post(f"{progress}/retry-removal", headers={**live, **HTMX})
    assert again.status_code == 409


async def test_a_removal_leaves_a_signature_that_was_applied_after_it_was_asked_for(
    client, db, owner, live, mail, run_jobs
):
    response = await client.post(REMOVE, headers=live)  # queued; no job has run
    assert response.status_code in (200, 303)
    response = await client.post(APPLY_TEST, data=form(), headers={**live, **HTMX})
    assert "Applied to admin@acme.test only" in response.text
    newer = mail.signature("admin@acme.test")

    await run_jobs()
    assert mail.signature("admin@acme.test") == newer
    for name in ("bea", "cal", "dan", "eve"):
        assert mail.signature(f"{name}@acme.test") == "", name
    removal = removals(await runs(db))[-1]
    assert (removal.status, removal.succeeded, removal.skipped) == (
        DeploymentStatus.COMPLETED,
        len(PEOPLE) - 1,
        1,
    )


async def test_each_removal_row_records_the_signature_it_is_about(
    client, db, owner, live, mail, run_jobs
):
    before = {name: (await person_row(db, name)).applied_at for name in PEOPLE}
    await remove_everywhere(client, live, run_jobs)
    removal = removals(await runs(db))[-1]
    async with db.session() as session:
        emails = dict((await session.execute(select(Employee.id, Employee.email))).all())
    recorded = {
        emails[item.employee_id].split("@")[0]: item.expected_applied_at
        for item in await items_of(db, removal)
    }
    assert recorded == before and all(recorded.values())


async def test_two_writes_to_one_mailbox_take_turns(app, db, owner, live, mail):
    """A removal job reaches a mailbox while another write to it is under way. It
    waits, and then goes by what that write recorded, not by what it read before."""
    dan, cal = await person_row(db, "dan"), await person_row(db, "cal")
    async with db.session() as session:
        run = Deployment(
            org_id=owner.org_id, trigger=DeploymentTrigger.REMOVE, total=1, status="running"
        )
        session.add(run)
        await session.flush()
        session.add(
            DeploymentItem(
                deployment_id=run.id, employee_id=dan.id, expected_applied_at=dan.applied_at
            )
        )
        await session.commit()
    writes = len(mail.writes)

    async with db.session() as writing:
        row = await writing.get(Employee, dan.id)
        assert await deploy_service._begin_write(writing, owner.org_id) is not None
        await deploy_service._lock_mailbox(writing, row)

        job = asyncio.create_task(
            deploy_service.remove_signature(db, app.state.google, dan.id, run.id)
        )
        await asyncio.sleep(0.5)
        assert not job.done() and len(mail.writes) == writes  # waiting for its turn

        # Nobody else's mailbox is held up.
        async with db.session() as other:
            await asyncio.wait_for(
                deploy_service._lock_mailbox(other, await other.get(Employee, cal.id)), timeout=5
            )

        # The write that was under way finishes: Dan has a newer signature now.
        row.applied_at = datetime.now(UTC)
        await writing.commit()

    outcome = await job
    assert outcome.status is None and len(mail.writes) == writes
    assert mail.signature("dan@acme.test") != ""
    assert [item.outcome for item in await items_of(db, run)] == [ItemOutcome.SUPERSEDED]


# --- ... and a later run copies that from the row it acts on, never from a new look -----------


@pytest.mark.parametrize("kind", ["retry", "override"])
async def test_a_write_just_before_a_retry_is_created_is_not_taken_for_its_target(
    app, client, db, owner, live, mail, run_jobs, monkeypatch, kind
):
    """The retry (or override) picks its mailboxes from the earlier run's rows. A
    moment later, before the new run is saved, another request writes a new
    signature to one of them. The new run must still be about the old signature,
    so its job leaves the new one alone."""
    name = "dan" if kind == "retry" else "bea"
    if kind == "retry":
        mail.fail["dan@acme.test"] = PermanentError("HTTP 400")
    else:
        mail.edit("bea@acme.test", OWN)
    await remove_everywhere(client, live, run_jobs)
    mail.fail.clear()
    source = removals(await runs(db))[-1]
    before = (await person_row(db, name)).applied_at
    genuine = deploy_service.unfinished_in

    async def then_a_write_commits(session, org_id, deployment_id):
        rows = await genuine(session, org_id, deployment_id)
        await set_row(db, name, applied_at=datetime.now(UTC))
        return rows

    monkeypatch.setattr(deploy_service, "unfinished_in", then_a_write_commits)
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        options = {"retry_of": source.id} if kind == "retry" else {"left_alone_of": source.id}
        run, targets = await deploy_service.create_removal(session, organization, **options)
    monkeypatch.setattr(deploy_service, "unfinished_in", genuine)

    target = await person_row(db, name)
    assert targets == [target.id] and target.applied_at != before
    (item,) = await items_of(db, run)
    assert item.expected_applied_at == before and item.forced is (kind == "override")

    held, writes = mail.signature(f"{name}@acme.test"), len(mail.writes)
    outcome = await deploy_service.remove_signature(db, app.state.google, target.id, run.id)
    assert outcome.status is None and len(mail.writes) == writes
    assert mail.signature(f"{name}@acme.test") == held != ""
    assert [row.outcome for row in await items_of(db, run)] == [ItemOutcome.SUPERSEDED]


async def test_a_resumed_removal_is_about_the_signature_its_rows_were_made_for(
    app, client, db, owner, live, mail, monkeypatch
):
    await _lose_the_jobs_of_a_removal(client, live, monkeypatch)
    before = (await person_row(db, "dan")).applied_at
    genuine = deploy_service._resume_targets

    async def then_a_write_commits(session, organization):
        chosen = await genuine(session, organization)
        await set_row(db, "dan", applied_at=datetime.now(UTC))
        return chosen

    monkeypatch.setattr(deploy_service, "_resume_targets", then_a_write_commits)
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        run, targets = await deploy_service.create_removal(session, organization, resume=True)
    monkeypatch.setattr(deploy_service, "_resume_targets", genuine)
    assert len(targets) == len(PEOPLE)

    dan = await person_row(db, "dan")
    expected = {item.employee_id: item.expected_applied_at for item in await items_of(db, run)}
    assert expected[dan.id] == before != dan.applied_at

    writes = len(mail.writes)
    outcome = await deploy_service.remove_signature(db, app.state.google, dan.id, run.id)
    assert outcome.status is None and len(mail.writes) == writes
    # Everyone else's is still the signature the removal was asked for.
    cal = await person_row(db, "cal")
    outcome = await deploy_service.remove_signature(db, app.state.google, cal.id, run.id)
    assert outcome.wrote and mail.signature("cal@acme.test") == ""
