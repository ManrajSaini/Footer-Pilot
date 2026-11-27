"""Settings > "Remove the signature from everyone": taking the signature out of every
mailbox FooterPilot wrote it to, and keeping it out."""

import uuid

import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.db import Database
from app.google.base import (
    GoogleGateways,
    NotAuthorizedError,
    PermanentError,
    RetryableError,
    SkipError,
)
from app.models import (
    ApplyStatus,
    Deployment,
    DeploymentItem,
    DeploymentStatus,
    DeploymentTrigger,
    Employee,
    EmployeeStatus,
    Organization,
    OrgStatus,
    Signature,
    User,
)
from app.services import deploy as deploy_service
from app.services import plans
from app.services.sync import sync_org
from app.tasks.billing import apply_plan_change
from app.tasks.deploy import enforce_all
from tests.fakes import ScriptedGmail
from tests.helpers import HTMX, form, sign_in

APPLY = "/app/designer/apply"
REMOVE = "/app/settings/remove-signatures"
WITH_MAILBOX = 10  # people in the fake directory who can hold a signature


@pytest.fixture
def mail(app: FastAPI) -> ScriptedGmail:
    gmail = ScriptedGmail()
    app.state.google = GoogleGateways(directory=app.state.google.directory, gmail=gmail)
    return gmail


@pytest.fixture
async def owner(app: FastAPI, db: Database, make_owner, mail) -> User:
    user = await make_owner("admin@acme.test")
    assert (await sync_org(db, app.state.google, app.state.storage, user.org_id)).ok
    return user


@pytest.fixture
async def headers(client: AsyncClient, owner) -> dict[str, str]:
    signed = sign_in(client, owner)
    await client.post("/app/designer/start", data={"template": "classic"}, headers=signed)
    return signed


@pytest.fixture
async def live(client: AsyncClient, headers, run_jobs, mail) -> dict[str, str]:
    """The default design applied to every mailbox."""
    response = await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    assert response.status_code == 200, response.text
    await run_jobs()
    assert len(mail.writes) == WITH_MAILBOX
    return headers


def squash(text: str) -> str:
    return " ".join(text.split())


async def employees(db: Database, org_id) -> list[Employee]:
    async with db.session() as session:
        rows = await session.execute(
            select(Employee).where(Employee.org_id == org_id).order_by(Employee.email)
        )
        return list(rows.scalars())


async def signed(db: Database, org_id) -> list[str]:
    """Addresses whose mailbox holds a signature FooterPilot wrote."""
    return [e.email for e in await employees(db, org_id) if e.applied_hash is not None]


async def signature_row(db: Database, org_id) -> Signature:
    async with db.session() as session:
        return (
            await session.execute(select(Signature).where(Signature.org_id == org_id))
        ).scalar_one()


async def deployments(db: Database) -> list[Deployment]:
    async with db.session() as session:
        rows = await session.execute(select(Deployment).order_by(Deployment.created_at))
        return list(rows.scalars())


async def remove(client: AsyncClient, headers) -> str:
    """Press the button; returns the progress page's address."""
    response = await client.post(REMOVE, headers=headers)
    assert response.status_code == 303, response.text
    return response.headers["location"]


# --- The button -----------------------------------------------------------------------


async def test_settings_offers_removal_with_the_number_of_mailboxes(client, owner, live):
    page = squash((await client.get("/app/settings")).text)
    assert f"{WITH_MAILBOX} mailboxes have the FooterPilot signature" in page
    assert f'action="{REMOVE}"' in page
    assert f"Remove the signature from {WITH_MAILBOX} mailboxes?" in page
    assert f"Remove from {WITH_MAILBOX} mailboxes </button>" in page
    assert "Their new emails will have <strong" in page
    # The other two ways to leave point at it.
    assert 'use "Remove the signature from everyone" first' in page


async def test_nothing_to_remove_means_no_button(client, owner, headers):
    page = squash((await client.get("/app/settings")).text)
    assert "No mailbox has the FooterPilot signature." in page
    assert f'action="{REMOVE}"' not in page
    assert "nothing is left behind in Gmail" in page  # the delete dialog


# --- Removing -------------------------------------------------------------------------


async def test_removal_empties_every_mailbox_and_switches_the_signature_off(
    client, db, owner, live, mail, run_jobs
):
    draft = (await signature_row(db, owner.org_id)).draft_design
    progress = await remove(client, live)
    await run_jobs()

    # Every mailbox that had the signature was written once more, with nothing.
    assert len(mail.writes) == 2 * WITH_MAILBOX
    cleared = mail.writes[WITH_MAILBOX:]
    assert {html for _, html in cleared} == {""}
    assert {email for email, _ in cleared} == set(mail.written_to[:WITH_MAILBOX])
    assert mail.signature("admin@acme.test") == ""

    # Recorded as if FooterPilot had never written to them.
    assert await signed(db, owner.org_id) == []
    people = [e for e in await employees(db, owner.org_id) if e.email in mail.written_to]
    assert {(e.apply_status, e.applied_at, e.apply_error) for e in people} == {
        (ApplyStatus.NEVER, None, None)
    }

    # The design is no longer live, and the draft is untouched.
    signature = await signature_row(db, owner.org_id)
    assert (signature.published_design, signature.published_at) == (None, None)
    assert signature.draft_design == draft
    # Empty in the database itself (SQL NULL), which is what the daily re-apply and
    # the other automatic runs test for.
    async with db.session() as session:
        assert await deploy_service.organizations_to_enforce(session) == []
        is_null = await session.execute(
            select(Signature.published_design.is_(None)).where(Signature.org_id == owner.org_id)
        )
        assert is_null.scalar_one() is True

    run = (await deployments(db))[-1]
    assert (run.trigger, run.status) == (DeploymentTrigger.REMOVE, DeploymentStatus.COMPLETED)
    assert (run.total, run.succeeded, run.failed, run.skipped) == (WITH_MAILBOX, WITH_MAILBOX, 0, 0)
    assert progress == f"/app/deployments/{run.id}"


async def test_progress_page_and_dashboard_describe_a_removal(client, owner, live, run_jobs):
    progress = await remove(client, live)
    running = squash((await client.get(progress)).text)
    assert "Removing the signature</h1>" in running and "Remove from everyone" in running
    assert f"Removing the signature: 0 of {WITH_MAILBOX} done" in running
    assert "One-time step for each person in Gmail" not in running  # no advice on applying
    assert "Removing" in (await client.get("/app")).text

    await run_jobs()
    done = squash((await client.get(progress)).text)
    assert f"Done. The signature was removed from {WITH_MAILBOX} mailboxes." in done
    assert "FooterPilot will not put it back until you choose" in done
    assert ">Removed</dt>" in done and 'href="/app/settings"' in done
    assert "hx-get" not in done  # finished: no more polling

    dashboard = squash((await client.get("/app")).text)
    assert "Removed from everyone" in dashboard
    assert f"{WITH_MAILBOX} mailboxes cleared" in dashboard
    assert "Not applied to everyone yet" in dashboard  # the Signature card


async def test_only_mailboxes_footerpilot_wrote_to_are_touched(
    client, db, owner, headers, mail, run_jobs
):
    # Excluded before anything was applied: FooterPilot never wrote to this mailbox,
    # so whatever signature the person made themselves must be left alone.
    james = next(e for e in await employees(db, owner.org_id) if e.email.startswith("james"))
    await client.post(
        f"/app/employees/{james.id}/excluded", data={"excluded": "true"}, headers=headers
    )
    await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    await run_jobs()
    assert james.email not in mail.written_to
    before = len(mail.writes)

    await remove(client, headers)
    await run_jobs()
    assert james.email not in mail.written_to
    assert len(mail.writes) == before + (WITH_MAILBOX - 1)


async def test_another_organisations_mailboxes_are_not_touched(
    app, client, db, owner, live, mail, run_jobs, make_owner
):
    other = await make_owner("admin@other.test")
    assert (await sync_org(db, app.state.google, app.state.storage, other.org_id)).ok
    other_headers = sign_in(client, other)
    await client.post("/app/designer/start", data={"template": "classic"}, headers=other_headers)
    await client.post(APPLY, data=form(), headers={**other_headers, **HTMX})
    await run_jobs()
    theirs = await signed(db, other.org_id)
    assert theirs

    await remove(client, sign_in(client, owner))
    await run_jobs()
    assert await signed(db, owner.org_id) == []
    assert await signed(db, other.org_id) == theirs
    assert (await signature_row(db, other.org_id)).published_design is not None
    assert all(mail.signature(email) != "" for email in theirs)


# --- It stays removed -----------------------------------------------------------------


async def test_nothing_automatic_puts_the_signature_back(
    app, client, db, owner, live, mail, run_jobs
):
    await remove(client, live)
    await run_jobs()
    writes = len(mail.writes)

    # The hourly sync, after someone's details changed.
    async with db.session() as session:
        liam = (
            await session.execute(select(Employee).where(Employee.email.like("liam%")))
        ).scalar_one()
        liam.job_title = "Changed"
        liam.photo_etag = None
        await session.commit()
    assert (await sync_org(db, app.state.google, app.state.storage, owner.org_id)).ok
    # The daily re-apply.
    assert await enforce_all(db) == 0
    # A plan change.
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        assert await apply_plan_change(session, organization) is None
    # Excluding and including someone.
    for excluded in ("true", "false"):
        await client.post(
            f"/app/employees/{liam.id}/excluded", data={"excluded": excluded}, headers=live
        )
    # Switching click counting off.
    await client.post("/app/settings", data={"daily_enforce": "1"}, headers=live)

    await run_jobs()
    assert len(mail.writes) == writes
    assert await signed(db, owner.org_id) == []


async def test_apply_to_everyone_puts_it_back(client, db, owner, live, mail, run_jobs):
    await remove(client, live)
    await run_jobs()

    response = await client.post(APPLY, data=form(), headers={**live, **HTMX})
    assert response.status_code == 200 and "HX-Redirect" in response.headers
    await run_jobs()
    assert len(await signed(db, owner.org_id)) == WITH_MAILBOX
    assert "Acme" in mail.signature("admin@acme.test")
    assert (await signature_row(db, owner.org_id)).published_design is not None


async def test_switching_off_a_signature_that_reached_no_mailbox(client, db, owner, headers):
    # Live, but in no mailbox (for example everyone was excluded when it was applied).
    async with db.session() as session:
        signature = (
            await session.execute(select(Signature).where(Signature.org_id == owner.org_id))
        ).scalar_one()
        signature.published_design = dict(signature.draft_design)
        await session.commit()
    page = squash((await client.get("/app/settings")).text)
    assert "it is switched on and would be applied" in page and "Switch it off </button>" in page

    progress = await remove(client, headers)
    assert (await signature_row(db, owner.org_id)).published_design is None
    run = (await deployments(db))[-1]
    assert (run.status, run.total) == (DeploymentStatus.COMPLETED, 0)
    assert "Done. No mailbox had the FooterPilot signature." in squash(
        (await client.get(progress)).text
    )


async def test_earlier_apply_failures_are_forgotten(client, db, owner, headers, mail, run_jobs):
    # One mailbox refused the signature when it was applied, so it never had it.
    mail.fail["liam.oconnor@acme.test"] = PermanentError("Google refused the change (HTTP 403)")
    await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    await run_jobs()
    assert "could not be updated" in (await client.get("/app")).text

    await remove(client, headers)
    await run_jobs()
    # Nothing was sent to that mailbox, and its old failure is no longer reported.
    assert mail.written_to.count("liam.oconnor@acme.test") == 0
    statuses = {e.apply_status for e in await employees(db, owner.org_id)}
    assert ApplyStatus.FAILED not in statuses and ApplyStatus.SKIPPED not in statuses
    assert "could not be updated" not in (await client.get("/app")).text


# --- When a mailbox cannot be cleared ---------------------------------------------------


async def test_a_mailbox_that_refuses_is_listed_and_can_be_tried_again(
    client, db, owner, live, mail, run_jobs
):
    mail.fail["liam.oconnor@acme.test"] = PermanentError("Google refused the change (HTTP 403)")
    progress = await remove(client, live)
    await run_jobs()

    run = (await deployments(db))[-1]
    assert run.status == DeploymentStatus.COMPLETED_WITH_ERRORS
    assert (run.succeeded, run.failed) == (WITH_MAILBOX - 1, 1)
    assert await signed(db, owner.org_id) == ["liam.oconnor@acme.test"]
    liam = next(e for e in await employees(db, owner.org_id) if e.email.startswith("liam"))
    assert (liam.apply_status, liam.apply_error) == (
        ApplyStatus.FAILED,
        "The company signature could not be removed from this mailbox",
    )

    page = squash((await client.get(progress)).text)
    assert f"Finished, but 1 of {WITH_MAILBOX} mailbox still has the signature." in page
    assert "Mailboxes that still have a signature" in page
    assert "liam.oconnor@acme.test" in page and "could not be removed" in page
    assert f'hx-post="{progress}/retry-removal"' in page and "Try again" in page
    assert "1 mailbox has the FooterPilot signature" in squash(
        (await client.get("/app/settings")).text
    )

    # Google lets it through now. "Try again" only goes to the mailbox that is left.
    del mail.fail["liam.oconnor@acme.test"]
    writes = len(mail.writes)
    again = await client.post(f"{progress}/retry-removal", headers={**live, **HTMX})
    assert again.status_code == 200 and again.headers["HX-Redirect"] != progress
    await run_jobs()
    assert mail.writes[writes:] == [("liam.oconnor@acme.test", "")]
    assert await signed(db, owner.org_id) == []
    assert "No mailbox has the FooterPilot signature." in squash(
        (await client.get("/app/settings")).text
    )


async def _removal_in_progress(db: Database, org_id, employee: Employee) -> Deployment:
    async with db.session() as session:
        run = Deployment(
            id=uuid.uuid4(),
            org_id=org_id,
            trigger=DeploymentTrigger.REMOVE,
            total=1,
            status=DeploymentStatus.RUNNING,
        )
        session.add(run)
        # The run's own list: a removal job does nothing for a mailbox not on it.
        session.add(
            DeploymentItem(
                deployment_id=run.id,
                employee_id=employee.id,
                expected_applied_at=employee.applied_at,
            )
        )
        await session.commit()
        return run


async def test_a_temporary_error_is_retried_and_reported_on_the_last_try(
    app, db, owner, live, mail
):
    james = next(e for e in await employees(db, owner.org_id) if e.email.startswith("james"))
    run = await _removal_in_progress(db, owner.org_id, james)
    mail.fail[james.email] = RetryableError("HTTP 503")

    with pytest.raises(RetryableError):  # the queue will try again
        await deploy_service.remove_signature(db, app.state.google, james.id, run.id)
    assert james.email in await signed(db, owner.org_id)

    outcome = await deploy_service.remove_signature(
        db, app.state.google, james.id, run.id, final_attempt=True
    )
    assert outcome.status == ApplyStatus.FAILED
    assert james.email in await signed(db, owner.org_id)
    assert (await deployments(db))[-1].status == DeploymentStatus.COMPLETED_WITH_ERRORS


async def test_a_mailbox_that_no_longer_exists_counts_as_removed(app, db, owner, live, mail):
    james = next(e for e in await employees(db, owner.org_id) if e.email.startswith("james"))
    run = await _removal_in_progress(db, owner.org_id, james)
    mail.fail[james.email] = SkipError("Mail service not enabled")

    outcome = await deploy_service.remove_signature(db, app.state.google, james.id, run.id)
    assert (outcome.status, outcome.wrote) == (ApplyStatus.NEVER, False)
    assert james.email not in await signed(db, owner.org_id)
    assert (await deployments(db))[-1].status == DeploymentStatus.COMPLETED


async def test_losing_access_part_way_stops_the_removal(client, db, owner, live, mail, run_jobs):
    mail.fail["admin@acme.test"] = NotAuthorizedError("unauthorized_client")
    await remove(client, live)
    await run_jobs()
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
    assert organization.status == OrgStatus.DISCONNECTED
    assert (await deployments(db))[-1].status == DeploymentStatus.FAILED
    assert "admin@acme.test" in await signed(db, owner.org_id)
    # Settings says what to do next.
    assert "Reconnect first" in squash((await client.get("/app/settings")).text)


# --- Not while something else is writing mailboxes ----------------------------------------


async def test_removal_waits_for_a_run_that_is_writing_mailboxes(
    client, db, owner, live, mail, run_jobs
):
    await client.post(APPLY, data=form(company_tagline="New"), headers={**live, **HTMX})
    applying = (await deployments(db))[-1]

    response = await client.post(REMOVE, headers=live)
    assert response.status_code == 409
    page = squash(response.text)
    assert "Signatures are being written to mailboxes right now" in page
    assert f'href="/app/deployments/{applying.id}"' in page
    # Nothing was switched off, and no removal was recorded.
    assert (await signature_row(db, owner.org_id)).published_design is not None
    assert [run.trigger for run in await deployments(db)].count(DeploymentTrigger.REMOVE) == 0
    # From a progress page ("Try again"), the admin is taken to the run in the way.
    htmx = await client.post(REMOVE, headers={**live, **HTMX})
    assert htmx.headers["HX-Redirect"] == f"/app/deployments/{applying.id}"

    await run_jobs()
    await remove(client, live)
    await run_jobs()
    assert await signed(db, owner.org_id) == []


async def test_apply_to_everyone_waits_for_a_removal(client, db, owner, live, mail, run_jobs):
    progress = await remove(client, live)
    response = await client.post(APPLY, data=form(), headers={**live, **HTMX})
    assert response.status_code == 200 and "HX-Redirect" not in response.headers
    assert "being removed from every mailbox" in response.text and progress in response.text
    assert (await signature_row(db, owner.org_id)).published_design is None

    await run_jobs()
    assert await signed(db, owner.org_id) == []


async def test_the_database_refuses_an_apply_and_a_removal_at_once(db, owner, live):
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        await deploy_service.create_deployment(session, organization, DeploymentTrigger.MANUAL)
        session.add(
            Deployment(
                id=uuid.uuid4(),
                org_id=owner.org_id,
                trigger=DeploymentTrigger.REMOVE,
                total=1,
                status=DeploymentStatus.RUNNING,
            )
        )
        with pytest.raises(Exception, match="uq_deployments_one_company_wide_in_progress"):
            await session.commit()


async def test_a_queued_apply_does_nothing_once_the_signature_is_off(app, db, owner, live, mail):
    """A job from an earlier run that starts after the design was withdrawn."""
    james = next(e for e in await employees(db, owner.org_id) if e.email.startswith("james"))
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        run, _ = await deploy_service.create_deployment(
            session, organization, DeploymentTrigger.SYNC, employee_ids={james.id}
        )
        signature = (
            await session.execute(select(Signature).where(Signature.org_id == owner.org_id))
        ).scalar_one()
        signature.published_design = None
        await session.commit()
    writes = len(mail.writes)

    outcome = await deploy_service.apply_signature(db, app.state.google, james.id, run.id)
    assert outcome.status is None and len(mail.writes) == writes


# --- Who may ----------------------------------------------------------------------------


async def test_removal_needs_the_owner_a_token_and_a_connection(client, db, owner, live, make_user):
    assert (await client.post(REMOVE)).status_code == 403  # no CSRF token
    colleague = sign_in(client, await make_user("bea@acme.test"))
    assert (await client.post(REMOVE, headers=colleague)).status_code == 403

    headers = sign_in(client, owner)
    await client.post("/app/settings/disconnect", headers=headers)
    response = await client.post(REMOVE, headers=headers)
    assert response.status_code == 303 and response.headers["location"] == "/app/setup"

    assert len(await signed(db, owner.org_id)) == WITH_MAILBOX
    assert (await signature_row(db, owner.org_id)).published_design is not None


async def test_delete_dialog_says_whether_signatures_are_left_behind(client, owner, live, run_jobs):
    before = squash((await client.get("/app/settings")).text)
    assert f"{WITH_MAILBOX} mailboxes still have the signature</strong>" in before
    assert "deleting the account does not remove it" in before

    await remove(client, live)
    await run_jobs()
    after = squash((await client.get("/app/settings")).text)
    assert "nothing is left behind in Gmail" in after
    assert "In emails already sent" in after


async def test_applying_again_goes_to_everyone_included_now_not_to_who_had_it_before(
    client, db, owner, headers, mail, run_jobs
):
    people = {e.email.split(".")[0].split("@")[0]: e for e in await employees(db, owner.org_id)}
    james, liam, aisha = people["james"], people["liam"], people["aisha"]
    # Before the first apply: James is excluded, and Liam's mailbox refuses.
    await client.post(
        f"/app/employees/{james.id}/excluded", data={"excluded": "true"}, headers=headers
    )
    mail.fail[liam.email] = PermanentError("Google refused the change (HTTP 403)")
    await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    await run_jobs()
    had_it = set(await signed(db, owner.org_id))
    assert james.email not in had_it and liam.email not in had_it and aisha.email in had_it

    await remove(client, headers)
    await run_jobs()
    # While it is off: Liam's mailbox starts working, and Aisha is excluded.
    del mail.fail[liam.email]
    await client.post(
        f"/app/employees/{aisha.id}/excluded", data={"excluded": "true"}, headers=headers
    )

    await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    await run_jobs()
    has_it = set(await signed(db, owner.org_id))
    # The rule is "everyone included today", whoever had it before:
    assert liam.email in has_it  # did not have it before, gets it now
    assert aisha.email not in has_it  # had it before, excluded since
    assert james.email not in has_it  # still excluded
    assert has_it == (had_it | {liam.email}) - {aisha.email}


# --- A mailbox is only ever written on behalf of the person who holds it now ------------


async def test_a_row_for_someone_who_left_never_causes_a_write_to_their_old_address(
    client, db, owner, live, mail, run_jobs
):
    """Their address may have been given to a new person, whose mailbox it now is."""
    async with db.session() as session:
        old = (
            await session.execute(select(Employee).where(Employee.email.like("james%")))
        ).scalar_one()
        address = old.email
        old.status = EmployeeStatus.REMOVED  # left the directory, signature still recorded
        # The newcomer with the same address was excluded, so FooterPilot wrote nothing.
        session.add(
            Employee(
                org_id=owner.org_id,
                google_user_id="g-new-james",
                email=address,
                full_name="James Newcomer",
                short_id="newjames",
                excluded=True,
            )
        )
        await session.commit()
    writes_before = mail.written_to.count(address)

    await remove(client, live)
    await run_jobs()
    # Nothing was sent to that address, and the old record is simply closed.
    assert mail.written_to.count(address) == writes_before
    assert await signed(db, owner.org_id) == []
    run = (await deployments(db))[-1]
    assert (run.status, run.succeeded, run.failed) == (DeploymentStatus.COMPLETED, WITH_MAILBOX, 0)


async def test_excluding_never_writes_to_an_address_someone_else_now_holds(
    app, db, owner, live, mail
):
    async with db.session() as session:
        old = (
            await session.execute(select(Employee).where(Employee.email.like("james%")))
        ).scalar_one()
        old.excluded = True
        session.add(
            Employee(
                org_id=owner.org_id,
                google_user_id="g-new-james",
                email=old.email.upper(),  # the same address, however it is written
                full_name="James Newcomer",
                short_id="newjames",
            )
        )
        await session.commit()
        old_id, address = old.id, old.email
    writes_before = mail.written_to.count(address)

    assert await deploy_service.clear_signature(db, app.state.google, old_id) is False
    assert mail.written_to.count(address) == writes_before
    assert address not in await signed(db, owner.org_id)


# --- Nothing new is written after Disconnect ---------------------------------------------


async def test_a_removal_queued_by_excluding_someone_does_not_run_after_disconnect(
    client, db, owner, live, mail, run_jobs
):
    james = next(e for e in await employees(db, owner.org_id) if e.email.startswith("james"))
    await client.post(
        f"/app/employees/{james.id}/excluded", data={"excluded": "true"}, headers=live
    )
    await client.post("/app/settings/disconnect", headers=live)
    writes = len(mail.writes)

    await run_jobs()
    assert len(mail.writes) == writes
    # Still on record, so that it can be removed once the domain is connected again.
    assert james.email in await signed(db, owner.org_id)


async def test_a_queued_apply_does_not_run_after_disconnect(app, db, owner, live, mail):
    james = next(e for e in await employees(db, owner.org_id) if e.email.startswith("james"))
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        run, _ = await deploy_service.create_deployment(
            session, organization, DeploymentTrigger.SYNC, employee_ids={james.id}
        )
        organization.status = OrgStatus.DISCONNECTED
        await session.commit()
    writes = len(mail.writes)
    outcome = await deploy_service.apply_signature(
        db, app.state.google, james.id, run.id, force=True
    )
    assert outcome.status is None and len(mail.writes) == writes


# --- Seats are for mailboxes that can hold a signature ------------------------------------


async def test_someone_without_gmail_takes_no_place_within_the_plans_limit(
    client, db, owner, headers, mail, run_jobs, monkeypatch
):
    monkeypatch.setattr(get_settings(), "free_plan_max_employees", 3)
    # First in line by address, but with no Gmail mailbox.
    async with db.session() as session:
        admin = (
            await session.execute(select(Employee).where(Employee.email == "admin@acme.test"))
        ).scalar_one()
        admin.has_mailbox = False
        await session.commit()
        organization = await session.get(Organization, owner.org_id)
        coverage = await plans.coverage(session, organization)
    # Nine people need a seat (Tom and the admin have no mailbox); three are covered.
    assert (coverage.included, coverage.covered, coverage.over) == (9, 3, 6)

    await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    await run_jobs()
    assert sorted(set(mail.written_to)) == [
        "aisha.khan@acme.test",
        "amelia.clarke@acme.test",
        "chen.wei@acme.test",
    ]
    people = {e.email: e for e in await employees(db, owner.org_id)}
    # Reported as skipped with the reason, not as "over the plan's limit".
    assert people["admin@acme.test"].apply_status == ApplyStatus.SKIPPED
    assert "no Gmail mailbox" in people["admin@acme.test"].apply_error
    assert people["james.okafor@acme.test"].apply_status == ApplyStatus.OVER_LIMIT


async def test_a_queued_apply_checks_the_plan_again_when_it_runs(
    app, db, owner, headers, mail, monkeypatch
):
    james = next(e for e in await employees(db, owner.org_id) if e.email.startswith("james"))
    async with db.session() as session:
        signature = (
            await session.execute(select(Signature).where(Signature.org_id == owner.org_id))
        ).scalar_one()
        signature.published_design = dict(signature.draft_design)
        await session.commit()
        organization = await session.get(Organization, owner.org_id)
        # Covered when the run is created ...
        run, targets = await deploy_service.create_deployment(
            session, organization, DeploymentTrigger.SYNC, employee_ids={james.id}
        )
    assert targets == [james.id]
    # ... and no longer when the job runs (a downgrade in between).
    monkeypatch.setattr(get_settings(), "free_plan_max_employees", 2)

    outcome = await deploy_service.apply_signature(db, app.state.google, james.id, run.id)
    assert outcome.status == ApplyStatus.OVER_LIMIT
    assert james.email not in mail.written_to
    james = next(e for e in await employees(db, owner.org_id) if e.email.startswith("james"))
    assert james.apply_status == ApplyStatus.OVER_LIMIT
    done = (await deployments(db))[-1]
    assert (done.status, done.skipped, done.succeeded) == (DeploymentStatus.COMPLETED, 1, 0)
