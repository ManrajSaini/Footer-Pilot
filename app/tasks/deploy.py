"""Signature deployment as background jobs: one job per mailbox."""

import contextlib
import logging
import uuid

from procrastinate import JobContext, RetryStrategy
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import Database
from app.google.base import RetryableError
from app.models import Deployment, DeploymentTrigger, Employee, Organization
from app.services import deploy as deploy_service
from app.services import employees as employee_service
from app.services import plans
from app.services.deploy import MAX_ATTEMPTS, DispatchFailed, NothingPublished
from app.tasks import procrastinate_app
from app.tasks.context import get_context

logger = logging.getLogger(__name__)

# Procrastinate retries while the number of earlier attempts is below `max_attempts`,
# so MAX_ATTEMPTS tries in total means MAX_ATTEMPTS - 1 here. Waits: 3, 9, 27, 81 s.
_RETRY = RetryStrategy(
    max_attempts=MAX_ATTEMPTS - 1, exponential_wait=3, retry_exceptions={RetryableError}
)


@procrastinate_app.task(
    name="deploy.apply_signature", queue="default", pass_context=True, retry=_RETRY
)
async def apply_signature_task(
    context: JobContext, employee_id: str, deployment_id: str, force: bool = False
) -> None:
    services = get_context()
    await deploy_service.apply_signature(
        services.db,
        services.google,
        uuid.UUID(employee_id),
        uuid.UUID(deployment_id),
        force=force,
        # On the last try a temporary error is recorded as a failure instead of raised.
        final_attempt=context.job.attempts >= MAX_ATTEMPTS - 1,
    )


@procrastinate_app.task(
    name="deploy.clear_signature", queue="default", pass_context=True, retry=_RETRY
)
async def clear_signature_task(context: JobContext, employee_id: str, force: bool = False) -> None:
    services = get_context()
    await deploy_service.clear_signature(
        services.db,
        services.google,
        uuid.UUID(employee_id),
        force=force,
        final_attempt=context.job.attempts >= MAX_ATTEMPTS - 1,
    )


@procrastinate_app.task(
    name="deploy.remove_signature", queue="default", pass_context=True, retry=_RETRY
)
async def remove_signature_task(
    context: JobContext, employee_id: str, deployment_id: str, force: bool = False
) -> None:
    # Whether a changed signature may be overridden is not a job argument: it is read
    # from the run's own list, where the admin's confirmation was recorded. `force`
    # is accepted and ignored, so that a job queued by an earlier version runs
    # (and does nothing: its run has no list) instead of failing.
    services = get_context()
    await deploy_service.remove_signature(
        services.db,
        services.google,
        uuid.UUID(employee_id),
        uuid.UUID(deployment_id),
        final_attempt=context.job.attempts >= MAX_ATTEMPTS - 1,
    )


async def start_removal(
    session: AsyncSession,
    organization: Organization,
    *,
    created_by: uuid.UUID | None = None,
    resume: bool = False,
    retry_of: uuid.UUID | None = None,
    left_alone_of: uuid.UUID | None = None,
) -> Deployment:
    """Record a removal and queue one job per mailbox on its list.

    With no option it is "Remove from everyone": the signature is taken offline
    and every mailbox that has it is listed. `resume` only finishes a removal whose
    jobs were lost. `retry_of` is "Try again" for what that run failed on or never
    reached, and `left_alone_of` is the admin's override for what that run left
    alone; both cover only mailboxes of that run and leave the design as it is (see
    `create_removal`). Raises DeploymentInProgress while another run is writing
    mailboxes.
    """
    deployment, targets = await deploy_service.create_removal(
        session,
        organization,
        created_by=created_by,
        resume=resume,
        retry_of=retry_of,
        left_alone_of=left_alone_of,
    )
    try:
        for employee_id in targets:
            # Same lock as applying, so a mailbox is only ever written by one job at a time.
            await remove_signature_task.configure(lock=f"employee:{employee_id}").defer_async(
                employee_id=str(employee_id), deployment_id=str(deployment.id)
            )
    except Exception as error:
        await deploy_service.abandon(session, deployment.id)
        raise DispatchFailed(deployment.id) from error
    return deployment


async def remove_changed_signature(
    session: AsyncSession, organization: Organization, employee_id: uuid.UUID
) -> Employee | None:
    """The admin's override for one excluded person: remove the signature from their
    Gmail although they changed it after FooterPilot set it.

    Returns None unless that is exactly the state the person is in.
    """
    employee = await session.get(Employee, employee_id)
    if (
        employee is None
        or employee.org_id != organization.id
        or not employee.excluded
        or not deploy_service.is_left_alone(employee)
    ):
        return None
    await clear_signature_task.configure(lock=f"employee:{employee.id}").defer_async(
        employee_id=str(employee.id), force=True
    )
    return employee


async def change_exclusion(
    session: AsyncSession, organization: Organization, employee_id: uuid.UUID, excluded: bool
) -> Employee | None:
    """Include or exclude one employee, and make their mailbox match.

    Excluding removes the company signature from their Gmail (if we put one there).
    Including applies the live signature to them straight away.
    Returns None if the employee is not in this organisation.
    """
    employee = await employee_service.set_excluded(session, organization.id, employee_id, excluded)
    if employee is None:
        return None
    if excluded and employee.applied_hash is not None:
        await clear_signature_task.configure(lock=f"employee:{employee.id}").defer_async(
            employee_id=str(employee.id)
        )
    # On the free plan this can change who is covered: excluding someone frees a place
    # for the next person, and including someone may put them over the limit.
    to_apply = await plans.refresh_coverage(session, organization)
    if not excluded and employee.is_active:
        to_apply.add(employee.id)
    if to_apply:
        # With no live signature yet there is nothing to apply: they will get it when
        # the admin applies to everyone. Anyone over the limit is left out by the
        # deployment itself.
        with contextlib.suppress(NothingPublished):
            await start_deployment(
                session, organization, DeploymentTrigger.SYNC, employee_ids=to_apply
            )
    return employee


async def start_deployment(
    session: AsyncSession,
    organization: Organization,
    trigger: DeploymentTrigger,
    *,
    created_by: uuid.UUID | None = None,
    employee_ids: set[uuid.UUID] | None = None,
    force: bool = False,
) -> Deployment:
    """Create a deployment and queue one job per eligible employee.

    `employee_ids` limits it to those people (still filtered for eligibility).
    `force` writes every mailbox even when its signature has not changed.
    Raises NothingPublished, DeploymentInProgress, or DispatchFailed when the jobs
    could not all be queued (the run is then closed as failed, and the hourly check
    brings the missed mailboxes up to date).
    """
    deployment, targets = await deploy_service.create_deployment(
        session, organization, trigger, created_by=created_by, employee_ids=employee_ids
    )
    try:
        for employee_id in targets:
            # The lock stops two jobs writing the same mailbox at once; different
            # mailboxes run in parallel.
            await apply_signature_task.configure(lock=f"employee:{employee_id}").defer_async(
                employee_id=str(employee_id), deployment_id=str(deployment.id), force=force
            )
    except Exception as error:
        await deploy_service.abandon(session, deployment.id)
        raise DispatchFailed(deployment.id) from error
    return deployment


async def deploy_changes_after_sync(
    db: Database, org_id: uuid.UUID, changed_ids: set[uuid.UUID]
) -> Deployment | None:
    """After a directory sync: update the people whose details changed, if a
    signature is live. New hires get theirs here.

    It also brings every other mailbox up to date that does not hold what it should
    (`out_of_date_ids`), and finishes removals that were lost. So whatever went
    wrong earlier, the next hourly sync puts it right, with or without the daily
    re-apply.
    """
    async with db.session() as session:
        organization = await session.get(Organization, org_id)
        if organization is None or not organization.is_connected:
            return None
        for employee_id in await deploy_service.excluded_with_signature(session, org_id):
            await clear_signature_task.configure(lock=f"employee:{employee_id}").defer_async(
                employee_id=str(employee_id)
            )
        busy = await deploy_service.deployment_in_progress(session, org_id) is not None
        if not busy and await deploy_service.removal_to_resume(session, organization):
            # "Remove from everyone" was asked for and some of its mailbox jobs never
            # ran: carry on where it stopped.
            return await start_removal(session, organization, resume=True)
        # Someone leaving can bring a person who was over the free limit within it.
        changed_ids = changed_ids | await plans.refresh_coverage(session, organization)
        if not busy:
            # Not while a run is still working through the mailboxes: the ones it has
            # not reached yet would look out of date. The next hour checks again.
            changed_ids = changed_ids | await deploy_service.out_of_date_ids(session, organization)
        if not changed_ids:
            return None
        try:
            return await start_deployment(
                session, organization, DeploymentTrigger.SYNC, employee_ids=changed_ids
            )
        except NothingPublished:
            return None


async def enforce_all(db: Database) -> int:
    """Daily: re-apply the live signature to everyone, undoing employees' own edits."""
    async with db.session() as session:
        org_ids = [
            organization.id
            for organization in await deploy_service.organizations_to_enforce(session)
        ]
    for org_id in org_ids:
        # Each organisation in its own session, so that trouble with one cannot stop
        # (or leave a broken transaction for) the others.
        try:
            async with db.session() as session:
                organization = await session.get(Organization, org_id)
                await start_deployment(session, organization, DeploymentTrigger.ENFORCE, force=True)
        except Exception:
            logger.exception("daily enforcement not started org_id=%s", org_id)
    logger.info("daily enforcement queued organisations=%s", len(org_ids))
    return len(org_ids)
