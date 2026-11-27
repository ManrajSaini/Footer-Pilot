"""Writing the signature into mailboxes.

A deployment is one run over a set of employees. Each mailbox is handled on its own
(`apply_signature`), so one failure never blocks the rest, and the deployment row
keeps running totals that the progress page reads.

Rendering goes through the same functions as the designer preview
(`build_org_context`, `employee_data`), so what was previewed is what is written.
"""

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import Database
from app.google.base import (
    GoogleError,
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
    ItemOutcome,
    Organization,
    OrgStatus,
    Signature,
    User,
)
from app.models.deployment import IN_PROGRESS
from app.services import accounts, plans
from app.services import banners as banner_service
from app.services import links as link_service
from app.services import signatures as signature_service
from app.signatures.render import SignatureTooLongError, render_signature
from app.signatures.schema import SignatureDesign

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5  # tries per mailbox before a temporary error is recorded as a failure
# A deployment still unfinished after this long is given up on (the worker was
# probably stopped), so that it cannot block new ones for ever.
STALE_AFTER = timedelta(minutes=30)
# How long the lists of runs that applied the signature are kept.
KEEP_RUN_LISTS = timedelta(days=7)

SKIP_NO_MAILBOX = "This person has no Gmail mailbox"
SKIP_NOT_ELIGIBLE = "No longer active, or excluded"
SKIP_DISCONNECTED = "FooterPilot was disconnected before this mailbox was reached"
FAIL_TOO_LONG = "The signature is too long for this person"
FAIL_TEMPORARY = "Google was temporarily unavailable. Use Retry failed to try again"
FAIL_NOT_REMOVED = "The company signature could not be removed from this mailbox"
SKIP_CHANGED = "The signature in Gmail is not the one FooterPilot set, so it was left as it is"
# How long Disconnect waits for mailbox writes that are already under way.
DRAIN_TIMEOUT_SECONDS = 45


class DeploymentInProgress(Exception):
    """A manual deployment is already running for this organisation."""


class NothingPublished(Exception):
    """There is no applied design to deploy."""


class Disconnected(Exception):
    """FooterPilot was disconnected from the domain, so nothing was written."""


class DispatchFailed(Exception):
    """A run was recorded but its mailbox jobs could not all be queued. The run has
    been marked as failed; the hourly check picks up whatever it missed."""

    def __init__(self, deployment_id: uuid.UUID) -> None:
        self.deployment_id = deployment_id
        super().__init__(f"deployment {deployment_id} could not be queued")


# Runs the admin starts for every mailbox. Only one may be in progress at a time.
COMPANY_WIDE = (DeploymentTrigger.MANUAL, DeploymentTrigger.REMOVE)


def signature_hash(html: str) -> str:
    return hashlib.sha256(html.encode("utf-8")).hexdigest()


# --- Who gets the signature -----------------------------------------------------------


def _eligible(org_id: uuid.UUID):
    """Active, not excluded by the admin, and covered by the organisation's plan.

    The rules themselves live in `app/services/plans.py`.
    """
    return plans.eligible(org_id)


async def eligible_employee_ids(
    session: AsyncSession, org_id: uuid.UUID, only: set[uuid.UUID] | None = None
) -> list[uuid.UUID]:
    query = select(Employee.id).where(Employee.org_id == org_id, *_eligible(org_id))
    if only is not None:
        query = query.where(Employee.id.in_(only))
    return list((await session.execute(query.order_by(Employee.email))).scalars())


async def count_eligible(session: AsyncSession, org_id: uuid.UUID) -> int:
    """How many mailboxes a run would write to: the number shown before one starts.

    People without a Gmail mailbox are handled by a run too, only to be reported as
    skipped, so they are not counted here.
    """
    result = await session.execute(
        select(func.count())
        .select_from(Employee)
        .where(Employee.org_id == org_id, *_eligible(org_id), Employee.has_mailbox.is_(True))
    )
    return result.scalar_one()


async def count_failed(session: AsyncSession, org_id: uuid.UUID) -> int:
    """Eligible employees whose latest attempt failed (skips are not counted)."""
    result = await session.execute(
        select(func.count())
        .select_from(Employee)
        .where(
            Employee.org_id == org_id,
            *_eligible(org_id),
            Employee.apply_status == ApplyStatus.FAILED,
        )
    )
    return result.scalar_one()


async def employees_needing_attention(session: AsyncSession, org_id: uuid.UUID) -> list[Employee]:
    """Eligible employees whose latest attempt failed or was skipped, with the reason."""
    result = await session.execute(
        select(Employee)
        .where(
            Employee.org_id == org_id,
            *_eligible(org_id),
            Employee.apply_status.in_([ApplyStatus.FAILED, ApplyStatus.SKIPPED]),
        )
        .order_by(Employee.apply_status, func.lower(Employee.full_name))
    )
    return list(result.scalars())


# --- Deployments ----------------------------------------------------------------------


async def expire_stale_deployments(session: AsyncSession, org_id: uuid.UUID) -> None:
    await session.execute(
        update(Deployment)
        .where(
            Deployment.org_id == org_id,
            Deployment.status.in_(IN_PROGRESS),
            Deployment.created_at < datetime.now(UTC) - STALE_AFTER,
        )
        .values(status=DeploymentStatus.FAILED, finished_at=datetime.now(UTC))
    )
    await session.commit()


async def get_deployment(
    session: AsyncSession, org_id: uuid.UUID, deployment_id: uuid.UUID
) -> Deployment | None:
    result = await session.execute(
        select(Deployment).where(Deployment.id == deployment_id, Deployment.org_id == org_id)
    )
    return result.scalar_one_or_none()


async def manual_deployment_in_progress(
    session: AsyncSession, org_id: uuid.UUID
) -> Deployment | None:
    """The run the admin started for everyone (applying or removing) that is still
    going, if there is one. The database allows only one at a time."""
    await expire_stale_deployments(session, org_id)
    result = await session.execute(
        select(Deployment).where(
            Deployment.org_id == org_id,
            Deployment.trigger.in_(COMPANY_WIDE),
            Deployment.status.in_(IN_PROGRESS),
        )
    )
    return result.scalar_one_or_none()


async def deployment_in_progress(session: AsyncSession, org_id: uuid.UUID) -> Deployment | None:
    """A company-wide or automatic deployment that is still writing mailboxes."""
    await expire_stale_deployments(session, org_id)
    result = await session.execute(
        select(Deployment)
        .where(
            Deployment.org_id == org_id,
            Deployment.trigger != DeploymentTrigger.TEST,
            Deployment.status.in_(IN_PROGRESS),
        )
        .order_by(Deployment.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def latest_deployment(session: AsyncSession, org_id: uuid.UUID) -> Deployment | None:
    """The most recent company-wide deployment (not a personal test)."""
    result = await session.execute(
        select(Deployment)
        .where(Deployment.org_id == org_id, Deployment.trigger != DeploymentTrigger.TEST)
        .order_by(Deployment.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def latest_test(session: AsyncSession, org_id: uuid.UUID) -> Deployment | None:
    """The most recent successful "Apply to me only"."""
    result = await session.execute(
        select(Deployment)
        .where(
            Deployment.org_id == org_id,
            Deployment.trigger == DeploymentTrigger.TEST,
            Deployment.succeeded > 0,
        )
        .order_by(Deployment.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def abandon(session: AsyncSession, deployment_id: uuid.UUID) -> None:
    """Close a run whose jobs could not be queued, so that it does not sit "in
    progress" (and block the next one) until it is given up on. Jobs of it that were
    queued find it closed and do nothing."""
    await session.rollback()
    await session.execute(
        update(Deployment)
        .where(Deployment.id == deployment_id, Deployment.status.in_(IN_PROGRESS))
        .values(status=DeploymentStatus.FAILED, finished_at=func.now())
    )
    await session.commit()
    logger.error("deployment abandoned: jobs could not be queued deployment_id=%s", deployment_id)


async def out_of_date_ids(session: AsyncSession, organization: Organization) -> set[uuid.UUID]:
    """Employees whose mailbox does not hold the signature it should hold now.

    Compares what would be written today with what was last written, for everyone
    a run would handle. It does not depend on knowing what changed, so it repairs
    work that was lost on the way: a run that was never created after a directory
    sync or a plan change, or mailbox jobs that were never queued.

    - Never written: out of date.
    - Written successfully: out of date when what should be there has changed.
    - Failed or skipped: out of date when what should be there has changed since
      that attempt (`attempted_hash`). An unchanged failure is left to "Retry
      failed", so a mailbox that keeps refusing is not retried every hour, but a
      new design or a plan change still reaches it.

    What an employee typed into Gmail themselves is not looked at: undoing that is
    the daily re-apply's job, and only when the admin has it switched on.
    """
    signature = await signature_service.get_signature(session, organization.id)
    if signature is None or signature.published_design is None:
        return set()
    design = SignatureDesign.model_validate(signature.published_design)
    try:
        org_ctx = await signature_service.build_org_context(session, organization, design)
    except signature_service.UnknownLogoError:
        logger.warning("signatures not checked: the logo is missing org_id=%s", organization.id)
        return set()

    rows = await session.execute(
        select(Employee).where(
            Employee.org_id == organization.id,
            *_eligible(organization.id),
            Employee.has_mailbox.is_(True),
            Employee.apply_status.in_(
                [ApplyStatus.NEVER, ApplyStatus.APPLIED, ApplyStatus.FAILED, ApplyStatus.SKIPPED]
            ),
        )
    )
    stale: set[uuid.UUID] = set()
    for employee in rows.scalars():
        if employee.apply_status == ApplyStatus.NEVER:
            stale.add(employee.id)
            continue
        try:
            html = render_signature(design, signature_service.employee_data(employee), org_ctx)
        except SignatureTooLongError:
            # Already recorded as too long: trying again would only fail again.
            if employee.apply_error != FAIL_TOO_LONG:
                stale.add(employee.id)
            continue
        wanted = signature_hash(html)
        last = (
            employee.applied_hash
            if employee.apply_status == ApplyStatus.APPLIED
            else employee.attempted_hash
        )
        if wanted != last:
            stale.add(employee.id)
    return stale


async def excluded_with_signature(session: AsyncSession, org_id: uuid.UUID) -> list[uuid.UUID]:
    """Excluded people whose mailbox still holds our signature and should not: the
    job that removes it was lost, failed, or did not run because the domain was
    disconnected at the time.

    Someone whose signature was looked at and left in place, because they had
    changed it, is not in this list: that one waits for the admin's own decision.
    Nothing else is read from the latest status, which may come from an earlier
    attempt to apply and says nothing about the removal.
    """
    result = await session.execute(
        select(Employee.id).where(
            Employee.org_id == org_id,
            Employee.excluded.is_(True),
            Employee.applied_hash.is_not(None),
            Employee.status != EmployeeStatus.REMOVED,
            Employee.apply_error.is_distinct_from(SKIP_CHANGED),
        )
    )
    return list(result.scalars())


async def publish_draft(session: AsyncSession, signature: Signature) -> None:
    """Make the current draft the live design, and give its links tracking addresses."""
    signature.published_design = dict(signature.draft_design)
    signature.published_at = datetime.now(UTC)
    signature.removal_requested_at = None  # the signature is wanted again
    # ...so whatever an earlier removal did not reach is not to be removed any more.
    await _supersede(session, signature.org_id)
    await session.commit()
    organization = await session.get(Organization, signature.org_id)
    await ensure_tracked_links(
        session, organization, SignatureDesign.model_validate(signature.published_design)
    )


async def ensure_tracked_links(
    session: AsyncSession, organization: Organization, design: SignatureDesign
) -> None:
    """Create tracking addresses for this design's links and the active banner."""
    active = await banner_service.active_banner(session, organization.id)
    await link_service.ensure_links(session, organization, design, active[0] if active else None)


async def create_deployment(
    session: AsyncSession,
    organization: Organization,
    trigger: DeploymentTrigger,
    *,
    created_by: uuid.UUID | None = None,
    employee_ids: set[uuid.UUID] | None = None,
) -> tuple[Deployment, list[uuid.UUID]]:
    """Record a deployment and decide who it covers. The caller queues the work.

    Raises NothingPublished, or DeploymentInProgress for a second manual deployment.
    """
    signature = await signature_service.get_signature(session, organization.id)
    if signature is None or signature.published_design is None:
        raise NothingPublished
    await expire_stale_deployments(session, organization.id)
    # Who the plan covers may have changed since the last run (a hire, an exclusion,
    # a plan change): bring the "over the limit" marks up to date first.
    await plans.refresh_coverage(session, organization)

    targets = await eligible_employee_ids(session, organization.id, employee_ids)
    deployment = Deployment(
        id=uuid.uuid4(),
        org_id=organization.id,
        trigger=trigger,
        created_by=created_by,
        total=len(targets),
        # Nothing to do: finished before it started.
        status=DeploymentStatus.RUNNING if targets else DeploymentStatus.COMPLETED,
        finished_at=None if targets else datetime.now(UTC),
    )
    session.add(deployment)
    session.add_all(
        DeploymentItem(deployment_id=deployment.id, employee_id=employee_id)
        for employee_id in targets
    )
    try:
        await session.commit()
    except IntegrityError as error:
        # The partial unique index allows one manual deployment in progress.
        await session.rollback()
        raise DeploymentInProgress from error
    logger.info(
        "deployment created org_id=%s deployment_id=%s trigger=%s total=%s",
        organization.id,
        deployment.id,
        trigger,
        len(targets),
    )
    return deployment, targets


async def _record(
    session: AsyncSession,
    employee: Employee,
    deployment_id: uuid.UUID | None,
    outcome: ApplyStatus,
    *,
    error: str | None = None,
    digest: str | None = None,
    item: ItemOutcome | None = None,
) -> None:
    """Store one mailbox's result and, in the same transaction, the deployment totals.

    `digest` is the hash of what was to be written. It is kept whatever the outcome,
    so the hourly check can tell whether a failed mailbox needs another try.
    """
    employee.apply_status = outcome
    employee.apply_error = error
    if digest is not None:
        employee.attempted_hash = digest
    if outcome is ApplyStatus.APPLIED:
        employee.applied_hash = digest
        employee.applied_at = datetime.now(UTC)
    await _tally(session, deployment_id, employee.id, outcome, item=item)
    await session.commit()


_ITEM_FOR = {
    ApplyStatus.APPLIED: ItemOutcome.APPLIED,
    ApplyStatus.FAILED: ItemOutcome.FAILED,
    ApplyStatus.SKIPPED: ItemOutcome.SKIPPED,
}


async def _pending_item(
    session: AsyncSession, deployment_id: uuid.UUID, employee_id: uuid.UUID
) -> DeploymentItem | None:
    """This mailbox's row on the run's list, if the run has not dealt with it yet."""
    result = await session.execute(
        select(DeploymentItem).where(
            DeploymentItem.deployment_id == deployment_id,
            DeploymentItem.employee_id == employee_id,
            DeploymentItem.outcome == ItemOutcome.PENDING,
        )
    )
    return result.scalar_one_or_none()


async def _tally(
    session: AsyncSession,
    deployment_id: uuid.UUID | None,
    employee_id: uuid.UUID,
    outcome: ApplyStatus,
    *,
    item: ItemOutcome | None = None,
) -> bool:
    """Close this mailbox's row on the run's list and add it to the run's totals
    (APPLIED counts as succeeded), closing the run if it was the last. The caller
    commits. Returns False, and counts nothing, when the mailbox is not on the list
    or has been counted already.

    The row is closed with one conditional statement, so of two deliveries of the
    same job only one gets to count, even if they overlap.
    """
    if deployment_id is None:
        return False
    claimed = await session.execute(
        update(DeploymentItem)
        .where(
            DeploymentItem.deployment_id == deployment_id,
            DeploymentItem.employee_id == employee_id,
            DeploymentItem.outcome == ItemOutcome.PENDING,
        )
        .values(outcome=item or _ITEM_FOR[outcome], finished_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
        .returning(DeploymentItem.id)
    )
    if claimed.first() is None:
        return False
    column = {
        ApplyStatus.APPLIED: Deployment.succeeded,
        ApplyStatus.FAILED: Deployment.failed,
        ApplyStatus.SKIPPED: Deployment.skipped,
    }[outcome]
    processed = Deployment.succeeded + Deployment.failed + Deployment.skipped + 1
    # Only failures make a run "completed with errors". A skipped mailbox (for
    # example someone with no Gmail) is expected and would otherwise taint every run.
    failures = Deployment.failed + (1 if outcome is ApplyStatus.FAILED else 0)
    finished = processed >= Deployment.total
    # One statement, so concurrent mailboxes cannot lose each other's increments
    # and exactly one of them sees the last count and closes the deployment.
    await session.execute(
        update(Deployment)
        .where(Deployment.id == deployment_id, Deployment.status.in_(IN_PROGRESS))
        .values(
            {
                column: column + 1,
                Deployment.status: case(
                    (
                        finished,
                        case(
                            (failures > 0, DeploymentStatus.COMPLETED_WITH_ERRORS),
                            else_=DeploymentStatus.COMPLETED,
                        ),
                    ),
                    else_=Deployment.status,
                ),
                Deployment.finished_at: case((finished, func.now()), else_=None),
            }
        )
    )
    return True


async def prune_run_lists(session: AsyncSession) -> int:
    """Delete the lists of runs that applied the signature, once they are a week old.
    They only matter while the run is going. Removal lists are kept: they are the
    record of what the admin confirmed. Returns how many rows went."""
    old_runs = select(Deployment.id).where(
        Deployment.trigger != DeploymentTrigger.REMOVE,
        Deployment.created_at < datetime.now(UTC) - KEEP_RUN_LISTS,
    )
    result = await session.execute(
        delete(DeploymentItem).where(DeploymentItem.deployment_id.in_(old_runs))
    )
    await session.commit()
    return result.rowcount or 0


async def _connection_lost(
    session: AsyncSession, organization: Organization, deployment_id: uuid.UUID | None
) -> None:
    """Delegation is gone: stop this deployment and send the owner back to setup."""
    organization.status = OrgStatus.DISCONNECTED
    if deployment_id is not None:
        await session.execute(
            update(Deployment)
            .where(Deployment.id == deployment_id, Deployment.status.in_(IN_PROGRESS))
            .values(status=DeploymentStatus.FAILED, finished_at=func.now())
        )
    await session.commit()
    logger.warning("deployment stopped: access lost org_id=%s", organization.id)


@dataclass(frozen=True)
class ApplyOutcome:
    status: ApplyStatus | None  # None: nothing was done (deployment over, or access lost)
    error: str | None = None
    wrote: bool = False  # True when Gmail was actually changed


async def _apply(
    session: AsyncSession,
    google: GoogleGateways,
    organization: Organization,
    employee: Employee,
    design: SignatureDesign,
    deployment_id: uuid.UUID | None,
    *,
    force: bool,
    final_attempt: bool,
) -> ApplyOutcome:
    """Render for one employee and write it to their mailbox if it changed."""
    if not employee.has_mailbox:
        await _record(session, employee, deployment_id, ApplyStatus.SKIPPED, error=SKIP_NO_MAILBOX)
        return ApplyOutcome(ApplyStatus.SKIPPED, SKIP_NO_MAILBOX)

    try:
        org_ctx = await signature_service.build_org_context(session, organization, design)
        html = render_signature(design, signature_service.employee_data(employee), org_ctx)
    except SignatureTooLongError:
        await _record(session, employee, deployment_id, ApplyStatus.FAILED, error=FAIL_TOO_LONG)
        return ApplyOutcome(ApplyStatus.FAILED, FAIL_TOO_LONG)

    digest = signature_hash(html)
    up_to_date = employee.apply_status == ApplyStatus.APPLIED and employee.applied_hash == digest
    if up_to_date and not force:
        # Already what the mailbox has: no call to Google.
        await _record(session, employee, deployment_id, ApplyStatus.APPLIED, digest=digest)
        return ApplyOutcome(ApplyStatus.APPLIED)

    try:
        await google.gmail.set_signature(employee.email, html)
    except NotAuthorizedError:
        await _connection_lost(session, organization, deployment_id)
        return ApplyOutcome(None)
    except SkipError as error:
        await _record(
            session, employee, deployment_id, ApplyStatus.SKIPPED, error=error.reason, digest=digest
        )
        return ApplyOutcome(ApplyStatus.SKIPPED, error.reason)
    except RetryableError:
        if not final_attempt:
            raise  # the job queue tries again later, with a growing delay
        await _record(
            session,
            employee,
            deployment_id,
            ApplyStatus.FAILED,
            error=FAIL_TEMPORARY,
            digest=digest,
        )
        return ApplyOutcome(ApplyStatus.FAILED, FAIL_TEMPORARY)
    except PermanentError as error:
        await _record(
            session, employee, deployment_id, ApplyStatus.FAILED, error=str(error), digest=digest
        )
        return ApplyOutcome(ApplyStatus.FAILED, str(error))

    # What Gmail now holds, in Gmail's own form. If a signature is ever to be removed
    # from this mailbox, this is how we tell ours from one the person typed in since.
    employee.mailbox_hash = await _read_back(google, employee.email)
    await _record(session, employee, deployment_id, ApplyStatus.APPLIED, digest=digest)
    return ApplyOutcome(ApplyStatus.APPLIED, wrote=True)


async def _read_back(google: GoogleGateways, email: str) -> str | None:
    """A hash of the signature Gmail holds for this address, or None if it could not
    be read (the signature is then treated as one we cannot identify)."""
    try:
        return signature_hash(await google.gmail.get_signature(email))
    except GoogleError:
        logger.warning("signature could not be read back after writing", exc_info=True)
        return None


def _writes_key(org_id: uuid.UUID) -> int:
    # The second half of the id; the billing lock uses the first.
    return int.from_bytes(org_id.bytes[8:16], "big", signed=True)


async def _begin_write(session: AsyncSession, org_id: uuid.UUID) -> Organization | None:
    """Join the organisation's mailbox writes. Returns the organisation, or None when
    it is no longer connected and nothing may be written.

    Every mailbox job calls this before it talks to Gmail, and holds a shared lock
    from here until its transaction ends, which is after the Gmail call. Disconnect
    takes the same lock exclusively (`lock_out_writes`): it waits for the jobs that
    are past this point, and every job that gets here later sees the disconnected
    state. So once Disconnect has returned, no write starts.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock_shared(:key)"), {"key": _writes_key(org_id)}
    )
    organization = (
        await session.execute(
            select(Organization)
            .where(Organization.id == org_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if organization is None or not organization.is_connected:
        return None
    return organization


async def _lock_mailbox(session: AsyncSession, employee: Employee) -> None:
    """Take this mailbox's turn, and read the employee's row again.

    Everything that writes to a mailbox calls this after `_begin_write` and before
    it decides anything, and holds the lock until its transaction ends, which is
    after the Gmail call and after the result is saved. So two writes to one
    mailbox never overlap, and each sees what the one before it recorded: a
    removal cannot empty a signature that an apply is just putting there.

    An advisory lock on the employee's id (the two-number form, which is a key
    space of its own, apart from the organisation's locks). It gets in the way of
    nothing else that reads or updates the employee.
    """
    raw = employee.id.bytes
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:high, :low)"),
        {
            "high": int.from_bytes(raw[:4], "big", signed=True),
            "low": int.from_bytes(raw[4:8], "big", signed=True),
        },
    )
    await session.refresh(employee)


async def lock_out_writes(
    session: AsyncSession, org_id: uuid.UUID, timeout_seconds: int | None = None
) -> bool:
    """Wait for mailbox writes already under way, and keep new ones out until this
    transaction ends. Returns False if they had not finished within the timeout: the
    transaction has then been rolled back, and the caller carries on without the lock.
    """
    timeout_seconds = timeout_seconds or DRAIN_TIMEOUT_SECONDS
    try:
        await session.execute(
            text("SELECT set_config('lock_timeout', :value, true)"),
            {"value": f"{timeout_seconds * 1000}ms"},
        )
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _writes_key(org_id)}
        )
        await session.execute(text("SELECT set_config('lock_timeout', '0', true)"))
    except DBAPIError:
        await session.rollback()
        logger.warning(
            "mailbox writes still under way after %ss org_id=%s", timeout_seconds, org_id
        )
        return False
    return True


async def apply_signature(
    db: Database,
    google: GoogleGateways,
    employee_id: uuid.UUID,
    deployment_id: uuid.UUID,
    *,
    force: bool = False,
    final_attempt: bool = False,
) -> ApplyOutcome:
    """Apply the published signature to one employee, as part of a deployment.

    Raises RetryableError (unless `final_attempt`), which the job queue retries.
    """
    async with db.session() as session:
        deployment = await session.get(Deployment, deployment_id)
        if deployment is None or not deployment.in_progress:
            return ApplyOutcome(None)  # cancelled, or stopped because access was lost
        employee = await session.get(Employee, employee_id)
        if employee is None or employee.org_id != deployment.org_id:
            return ApplyOutcome(None)
        if await _pending_item(session, deployment_id, employee_id) is None:
            # Not on this run's list, or the run already has this mailbox's result:
            # the job was delivered a second time. Nothing is written or counted.
            return ApplyOutcome(None)
        organization = await _begin_write(session, deployment.org_id)
        if organization is None:
            # Disconnected since this job was queued: nothing more is written.
            return ApplyOutcome(None)
        await _lock_mailbox(session, employee)
        if await _pending_item(session, deployment_id, employee_id) is None:
            return ApplyOutcome(None)  # the other delivery of this job got here first
        signature = await signature_service.get_signature(session, organization.id)
        if signature is None or signature.published_design is None:
            # Taken offline since this job was queued ("Remove from everyone").
            return ApplyOutcome(None)

        if not employee.is_active or employee.excluded:
            await _record(
                session, employee, deployment_id, ApplyStatus.SKIPPED, error=SKIP_NOT_ELIGIBLE
            )
            return ApplyOutcome(ApplyStatus.SKIPPED, SKIP_NOT_ELIGIBLE)

        if employee.has_mailbox and not await plans.is_covered(session, employee):
            # The plan covered this person when the run was created and no longer
            # does (a downgrade, or fewer seats, in between).
            employee.apply_status = ApplyStatus.OVER_LIMIT
            employee.apply_error = plans.OVER_LIMIT_REASON
            await _tally(session, deployment_id, employee.id, ApplyStatus.SKIPPED)
            await session.commit()
            return ApplyOutcome(ApplyStatus.OVER_LIMIT, plans.OVER_LIMIT_REASON)

        design = SignatureDesign.model_validate(signature.published_design)
        return await _apply(
            session,
            google,
            organization,
            employee,
            design,
            deployment_id,
            force=force,
            final_attempt=final_attempt,
        )


class Emptied(StrEnum):
    """What came of trying to empty one mailbox's signature."""

    REMOVED = "removed"
    NOTHING_THERE = "nothing_there"  # already empty, or not this person's mailbox any more
    NOT_OURS = "not_ours"  # it holds something we cannot identify as ours: left alone


async def _empty_mailbox(
    session: AsyncSession,
    google: GoogleGateways,
    organization: Organization,
    employee: Employee,
    *,
    force: bool = False,
) -> Emptied:
    """Empty the signature in one person's Gmail, if it is safe to.

    Three things are checked first, in this order:

    1. Our own records: the row still stands for its address (`_still_holds_address`).
    2. Google, now: the address still belongs to this very account. Our copy of the
       directory can be an hour old, and the address may have changed hands since.
    3. Gmail, now: the signature there is the one we wrote (it matches what Gmail
       held straight after our last write). If the person has changed it, or we
       have no record to compare with, it is left alone, unless the admin has asked
       for it to be removed regardless (`force`).

    Raises NotAuthorizedError, RetryableError or PermanentError.
    """
    if not await _still_holds_address(session, employee):
        return Emptied.NOTHING_THERE
    admin_email = await accounts.owner_email(session, organization)
    if admin_email is None:
        return Emptied.NOT_OURS  # nobody to ask Google as: do not guess
    try:
        holder = await google.directory.find_user_id(admin_email, employee.email)
    except NotAuthorizedError:
        raise
    except GoogleError as error:
        raise RetryableError(f"could not check who holds the address: {error}") from error
    if holder != employee.google_user_id:
        return Emptied.NOTHING_THERE

    try:
        current = await google.gmail.get_signature(employee.email)
    except SkipError:
        return Emptied.NOTHING_THERE  # no mailbox
    if not current.strip():
        return Emptied.NOTHING_THERE
    ours = employee.mailbox_hash is not None and signature_hash(current) == employee.mailbox_hash
    if not ours and not force:
        return Emptied.NOT_OURS

    try:
        await google.gmail.set_signature(employee.email, "")
    except SkipError:
        return Emptied.NOTHING_THERE
    return Emptied.REMOVED


async def clear_signature(
    db: Database,
    google: GoogleGateways,
    employee_id: uuid.UUID,
    *,
    force: bool = False,
    final_attempt: bool = False,
) -> bool:
    """Remove the signature FooterPilot wrote to an excluded person's mailbox.

    Only a mailbox we wrote to is touched (`applied_hash` is set), and only while the
    signature there is still ours (see `_empty_mailbox`). One the person has changed
    is left in place: the row says so and stays on record as holding a signature, so
    the admin can see it and choose to remove it regardless. That choice is `force`,
    and it applies to this one mailbox only.
    Returns True if the mailbox was emptied. Raises RetryableError unless `final_attempt`.
    """
    async with db.session() as session:
        employee = await session.get(Employee, employee_id)
        if employee is None or not employee.excluded or employee.applied_hash is None:
            return False  # included again in the meantime, or nothing of ours is there
        organization = await _begin_write(session, employee.org_id)
        if organization is None:
            # Disconnected since this was queued. The record of our signature is kept,
            # so the removal is finished after a reconnect.
            return False
        await _lock_mailbox(session, employee)
        if not employee.excluded or employee.applied_hash is None:
            return False  # changed while this waited for the mailbox
        if force and not is_left_alone(employee):
            return False  # no longer the state the admin was shown when confirming

        try:
            result = await _empty_mailbox(session, google, organization, employee, force=force)
        except NotAuthorizedError:
            await _connection_lost(session, organization, None)
            return False
        except (RetryableError, PermanentError) as error:
            if isinstance(error, RetryableError) and not final_attempt:
                raise
            if not force:  # a failed override leaves the row as it was, to confirm again
                employee.apply_status = ApplyStatus.FAILED
                employee.apply_error = FAIL_NOT_REMOVED
            await session.commit()
            return False

        if result is Emptied.NOT_OURS:
            employee.apply_status = ApplyStatus.SKIPPED
            employee.apply_error = SKIP_CHANGED
        else:
            _forget_signature(employee)
        await session.commit()
        if result is Emptied.REMOVED:
            logger.info(
                "signature removed for excluded employee org_id=%s forced=%s",
                employee.org_id,
                force,
            )
        return result is Emptied.REMOVED


# --- Removing the signature from everyone -----------------------------------------------


def _forget_signature(employee: Employee) -> None:
    """Record a mailbox as one FooterPilot has no signature in."""
    employee.applied_hash = None
    employee.attempted_hash = None
    employee.mailbox_hash = None
    employee.applied_at = None
    employee.apply_status = ApplyStatus.NEVER
    employee.apply_error = None


async def _still_holds_address(session: AsyncSession, employee: Employee) -> bool:
    """Whether this row is still the person behind its email address.

    A mailbox is written by address. A row for someone who has left the directory
    keeps their old address, which the company may since have given to someone
    else, so such a row must never cause a write: it would land in the new person's
    mailbox. The same goes for an address another current row now carries.
    """
    if employee.status == EmployeeStatus.REMOVED:
        return False
    taken = await session.execute(
        select(Employee.id).where(
            Employee.org_id == employee.org_id,
            Employee.id != employee.id,
            func.lower(Employee.email) == employee.email.lower(),
            Employee.status != EmployeeStatus.REMOVED,
        )
    )
    return taken.first() is None


def _has_our_signature(org_id: uuid.UUID):
    """Mailboxes FooterPilot wrote a signature to, whatever the person's status now."""
    return (Employee.org_id == org_id, Employee.applied_hash.is_not(None))


async def count_with_signature(session: AsyncSession, org_id: uuid.UUID) -> int:
    result = await session.execute(
        select(func.count()).select_from(Employee).where(*_has_our_signature(org_id))
    )
    return result.scalar_one()


async def employees_with_signature(session: AsyncSession, org_id: uuid.UUID) -> list[Employee]:
    result = await session.execute(
        select(Employee)
        .where(*_has_our_signature(org_id))
        .order_by(func.lower(Employee.full_name), Employee.email)
    )
    return list(result.scalars())


def _left_alone(org_id: uuid.UUID):
    """Mailboxes a removal skipped because the signature there was not ours any more."""
    return (
        *_has_our_signature(org_id),
        Employee.apply_status == ApplyStatus.SKIPPED,
        Employee.apply_error == SKIP_CHANGED,
    )


def is_left_alone(employee: Employee) -> bool:
    """The same as `_left_alone`, for a row already loaded."""
    return (
        employee.applied_hash is not None
        and employee.apply_status == ApplyStatus.SKIPPED
        and employee.apply_error == SKIP_CHANGED
    )


async def count_left_alone(session: AsyncSession, org_id: uuid.UUID) -> int:
    result = await session.execute(
        select(func.count()).select_from(Employee).where(*_left_alone(org_id))
    )
    return result.scalar_one()


def _removal_runs(org_id: uuid.UUID):
    return select(Deployment.id).where(
        Deployment.org_id == org_id, Deployment.trigger == DeploymentTrigger.REMOVE
    )


async def _supersede(
    session: AsyncSession, org_id: uuid.UUID, employee_ids: list[uuid.UUID] | None = None
) -> None:
    """Close the items earlier removal runs never reached (all of them, or those of
    the given people). The caller commits."""
    query = update(DeploymentItem).where(
        DeploymentItem.deployment_id.in_(_removal_runs(org_id)),
        DeploymentItem.outcome == ItemOutcome.PENDING,
    )
    if employee_ids is not None:
        query = query.where(DeploymentItem.employee_id.in_(employee_ids))
    await session.execute(query.values(outcome=ItemOutcome.SUPERSEDED, finished_at=func.now()))


async def removal_to_resume(session: AsyncSession, organization: Organization) -> list[uuid.UUID]:
    """The mailboxes of `_resume_targets`."""
    return [employee_id for employee_id, _ in await _resume_targets(session, organization)]


async def _resume_targets(
    session: AsyncSession, organization: Organization
) -> list[tuple[uuid.UUID, datetime | None]]:
    """Mailboxes that a removal from everyone was meant to empty and never reached,
    each with the signature its row was made for (`expected_applied_at`).

    While a removal stands (`removal_requested_at`), these are the mailboxes on a
    finished or stopped removal run's list that the run itself never dealt with:
    their job was lost, or the run was stopped first. This is read from the run's
    own list, not from the employee's latest status, which may be an old failure to
    *apply* and says nothing about the removal.

    Not in this list: mailboxes the run failed on or left alone (the admin decides
    about those), overrides the admin confirmed (they are not repeated without the
    admin), and a signature written after the removal was asked for (an "Apply to
    me only").
    """
    signature = await signature_service.get_signature(session, organization.id)
    if signature is None or signature.removal_requested_at is None:
        return []
    result = await session.execute(
        select(Employee.id, DeploymentItem.expected_applied_at)
        .join(DeploymentItem, DeploymentItem.employee_id == Employee.id)
        .join(Deployment, Deployment.id == DeploymentItem.deployment_id)
        .where(
            Deployment.org_id == organization.id,
            Deployment.trigger == DeploymentTrigger.REMOVE,
            Deployment.status.not_in(IN_PROGRESS),
            DeploymentItem.outcome == ItemOutcome.PENDING,
            DeploymentItem.forced.is_(False),
            *_has_our_signature(organization.id),
            Employee.applied_at.is_not_distinct_from(DeploymentItem.expected_applied_at),
        )
        .order_by(Employee.email)
    )
    # Each mailbox once.
    return list({employee_id: expected for employee_id, expected in result.all()}.items())


@dataclass(frozen=True)
class Unfinished:
    """A mailbox on a removal run's list that still holds the signature because of
    what that run did, or did not do, with it."""

    employee: Employee
    item: DeploymentItem
    kind: str  # "left_alone" | "failed" | "not_reached"

    @property
    def overridable(self) -> bool:
        """The admin may confirm removing whatever it holds: it was left alone, or
        an override already confirmed for it failed or never ran."""
        return self.kind == "left_alone" or self.item.forced

    @property
    def retryable(self) -> bool:
        """An ordinary removal may be tried again. Never an override: that is
        confirmed again, not repeated."""
        return self.kind != "left_alone" and not self.item.forced


async def unfinished_in(
    session: AsyncSession, org_id: uuid.UUID, deployment_id: uuid.UUID
) -> list[Unfinished]:
    """What one removal run left unfinished, as far as it is still true.

    Bound to the run's own rows: a mailbox qualifies only if its row in this run
    says so, the mailbox still holds the very signature that row was made for
    (`expected_applied_at`; a state that went away and came back later belongs to
    a later run, not to this one), and it is still in the state the row describes.
    This is what the run's page lists, and the only thing "Try again" and the
    override can act on. It can only get shorter between showing and confirming.
    """
    result = await session.execute(
        select(Employee, DeploymentItem)
        .join(DeploymentItem, DeploymentItem.employee_id == Employee.id)
        .join(Deployment, Deployment.id == DeploymentItem.deployment_id)
        .where(
            Deployment.id == deployment_id,
            Deployment.org_id == org_id,
            Deployment.trigger == DeploymentTrigger.REMOVE,
            DeploymentItem.outcome.in_(
                [ItemOutcome.FAILED, ItemOutcome.LEFT_ALONE, ItemOutcome.PENDING]
            ),
            *_has_our_signature(org_id),
            Employee.applied_at.is_not_distinct_from(DeploymentItem.expected_applied_at),
        )
        .order_by(DeploymentItem.outcome, func.lower(Employee.full_name), Employee.email)
    )
    rows = []
    for employee, item in result.all():
        left_alone = is_left_alone(employee)
        if item.outcome == ItemOutcome.LEFT_ALONE:
            kind = "left_alone" if left_alone else None
        elif item.outcome == ItemOutcome.FAILED:
            # A failed override leaves the row "left alone"; a failed ordinary
            # removal marks it as not removed.
            still = (
                left_alone
                if item.forced
                else employee.apply_status == ApplyStatus.FAILED
                and employee.apply_error == FAIL_NOT_REMOVED
            )
            kind = "failed" if still else None
        else:
            kind = "not_reached" if not item.forced or left_alone else None
        if kind is not None:
            rows.append(Unfinished(employee, item, kind))
    return rows


async def left_alone_in(
    session: AsyncSession, org_id: uuid.UUID, deployment_id: uuid.UUID
) -> list[Employee]:
    """The mailboxes an override from this run's page would act on."""
    rows = await unfinished_in(session, org_id, deployment_id)
    return [row.employee for row in rows if row.overridable]


async def retryable_in(
    session: AsyncSession, org_id: uuid.UUID, deployment_id: uuid.UUID
) -> list[Employee]:
    """The mailboxes "Try again" on this run's page would act on."""
    rows = await unfinished_in(session, org_id, deployment_id)
    return [row.employee for row in rows if row.retryable]


async def create_removal(
    session: AsyncSession,
    organization: Organization,
    *,
    created_by: uuid.UUID | None = None,
    resume: bool = False,
    retry_of: uuid.UUID | None = None,
    left_alone_of: uuid.UUID | None = None,
) -> tuple[Deployment, list[uuid.UUID]]:
    """Record a run that removes the signature, and the exact mailboxes it is for.
    The caller queues the work. Four kinds:

    - From everyone (the default). The live design is withdrawn first (the draft is
      kept), which is what stops the hourly sync, the daily re-apply and plan
      changes from putting the signature back. "Apply to everyone" makes it live
      again. The request is recorded (`removal_requested_at`). The run covers every
      mailbox FooterPilot wrote a signature to.
    - `resume`: only the mailboxes an earlier removal never reached.
    - `retry_of`: "Try again". Only the mailboxes the given run failed on or never
      reached (`retryable_in`).
    - `left_alone_of`: an override. Only the mailboxes that the given run left
      alone because the person had changed the signature (`left_alone_in`), and
      this time whatever they hold is removed.

    Only the first kind touches the design, or any mailbox outside an earlier
    run's list. The list is stored with the run (`DeploymentItem`), and a removal
    job does nothing for a mailbox that is not on it. Each row also records which
    signature it is about (`expected_applied_at`). For a removal from everyone that
    is the mailbox's last write, read in the same statement that picks the
    mailboxes. The other three kinds copy it from the earlier run's row they are
    acting on, and never read the mailbox's last write again: a signature applied
    in the meantime, even a moment before this run is created, is not the one that
    row was about, and the job will leave it.

    Raises DeploymentInProgress while any other run is writing mailboxes: a mailbox
    being written now could otherwise be missed.
    """
    if await deployment_in_progress(session, organization.id) is not None:
        raise DeploymentInProgress

    forced = left_alone_of is not None
    # Each mailbox with the signature the run is to remove from it.
    chosen: list[tuple[uuid.UUID, datetime | None]]
    if left_alone_of is not None or retry_of is not None:
        rows = await unfinished_in(session, organization.id, left_alone_of or retry_of)
        chosen = [
            (row.employee.id, row.item.expected_applied_at)
            for row in rows
            if (row.overridable if forced else row.retryable)
        ]
    elif resume:
        chosen = await _resume_targets(session, organization)
    else:
        signature = await signature_service.get_signature(session, organization.id)
        if signature is not None:
            signature.published_design = None
            signature.published_at = None
            signature.removal_requested_at = datetime.now(UTC)

        # People FooterPilot could not give the signature to ("failed", "skipped")
        # have nothing to remove, and that result no longer means anything.
        await session.execute(
            update(Employee)
            .where(
                Employee.org_id == organization.id,
                Employee.applied_hash.is_(None),
                Employee.apply_status.in_([ApplyStatus.FAILED, ApplyStatus.SKIPPED]),
            )
            .values(apply_status=ApplyStatus.NEVER, apply_error=None)
        )
        result = await session.execute(
            select(Employee.id, Employee.applied_at)
            .where(*_has_our_signature(organization.id))
            .order_by(Employee.email)
        )
        chosen = [(employee_id, applied_at) for employee_id, applied_at in result.all()]

    targets = [employee_id for employee_id, _ in chosen]
    # This run takes over whatever earlier runs did not reach for these mailboxes.
    if targets:
        await _supersede(session, organization.id, targets)
    deployment = Deployment(
        id=uuid.uuid4(),
        org_id=organization.id,
        trigger=DeploymentTrigger.REMOVE,
        created_by=created_by,
        total=len(targets),
        status=DeploymentStatus.RUNNING if targets else DeploymentStatus.COMPLETED,
        finished_at=None if targets else datetime.now(UTC),
    )
    session.add(deployment)
    session.add_all(
        DeploymentItem(
            deployment_id=deployment.id,
            employee_id=employee_id,
            forced=forced,
            expected_applied_at=expected,
        )
        for employee_id, expected in chosen
    )
    try:
        await session.commit()
    except IntegrityError as error:
        # Someone started "Apply to everyone" at the same moment.
        await session.rollback()
        raise DeploymentInProgress from error
    logger.info(
        "removal created org_id=%s deployment_id=%s total=%s resume=%s retry=%s forced=%s",
        organization.id,
        deployment.id,
        len(targets),
        resume,
        retry_of is not None,
        forced,
    )
    return deployment, targets


async def remove_signature(
    db: Database,
    google: GoogleGateways,
    employee_id: uuid.UUID,
    deployment_id: uuid.UUID,
    *,
    final_attempt: bool = False,
) -> ApplyOutcome:
    """Empty one mailbox's signature, as part of a removal run.

    Only a mailbox on the run's own list is touched, and only once. Only a mailbox
    FooterPilot wrote to, and only while the signature there is still ours (see
    `_empty_mailbox`), unless the admin confirmed an override for this very mailbox
    in this very run (`DeploymentItem.forced`).

    And only the signature the row was made for. This job may run long after its
    run was created. If the mailbox has been written since (an "Apply to me", the
    hourly update), what it holds now is a newer signature, which nobody asked
    this run to remove: the job leaves it. That is checked here, with the
    mailbox's lock held, so no write can slip in between the check and the
    emptying.
    Raises RetryableError (unless `final_attempt`), which the job queue retries.
    """
    async with db.session() as session:
        deployment = await session.get(Deployment, deployment_id)
        if deployment is None or not deployment.in_progress:
            return ApplyOutcome(None)
        employee = await session.get(Employee, employee_id)
        if employee is None or employee.org_id != deployment.org_id:
            return ApplyOutcome(None)
        if await _pending_item(session, deployment_id, employee_id) is None:
            return ApplyOutcome(None)  # not on this run's list, or already dealt with
        organization = await _begin_write(session, deployment.org_id)
        if organization is None:
            return ApplyOutcome(None)  # disconnected: nothing more is written
        await _lock_mailbox(session, employee)
        item = await _pending_item(session, deployment_id, employee_id)
        if item is None:
            return ApplyOutcome(None)  # the other delivery of this job got here first
        forced = item.forced
        newer = (
            employee.applied_hash is not None and employee.applied_at != item.expected_applied_at
        )
        if newer or (forced and not is_left_alone(employee)):
            # Written since this row was made: a newer signature, not the one the
            # run is about. Or, for an override, no longer what the admin confirmed.
            await _tally(
                session,
                deployment_id,
                employee.id,
                ApplyStatus.SKIPPED,
                item=ItemOutcome.SUPERSEDED,
            )
            await session.commit()
            return ApplyOutcome(None)

        result = Emptied.NOTHING_THERE
        if employee.applied_hash is not None:
            try:
                result = await _empty_mailbox(session, google, organization, employee, force=forced)
            except NotAuthorizedError:
                await _connection_lost(session, organization, deployment_id)
                return ApplyOutcome(None)
            except (RetryableError, PermanentError) as error:
                if isinstance(error, RetryableError) and not final_attempt:
                    raise
                if forced:
                    # The row stays "left alone", so the override can be confirmed again.
                    await _tally(session, deployment_id, employee.id, ApplyStatus.FAILED)
                    await session.commit()
                else:
                    await _record(
                        session, employee, deployment_id, ApplyStatus.FAILED, error=FAIL_NOT_REMOVED
                    )
                return ApplyOutcome(ApplyStatus.FAILED, FAIL_NOT_REMOVED)

        if result is Emptied.NOT_OURS:
            # Still on record (`applied_hash` stays), so the admin can see it and
            # choose to remove it regardless.
            await _record(
                session,
                employee,
                deployment_id,
                ApplyStatus.SKIPPED,
                error=SKIP_CHANGED,
                item=ItemOutcome.LEFT_ALONE,
            )
            return ApplyOutcome(ApplyStatus.SKIPPED, SKIP_CHANGED)

        # Back to how a mailbox we never wrote to is recorded.
        _forget_signature(employee)
        await _tally(
            session,
            deployment_id,
            employee.id,
            ApplyStatus.APPLIED,
            item=ItemOutcome.REMOVED if result is Emptied.REMOVED else ItemOutcome.NOTHING_THERE,
        )
        await session.commit()
        return ApplyOutcome(ApplyStatus.NEVER, wrote=result is Emptied.REMOVED)


class NotInDirectory(Exception):
    """The signed-in admin has no employee record to apply a test signature to."""


class OverPlanLimit(Exception):
    """The admin's own mailbox is not one of those the free plan covers."""


async def apply_to_self(
    session: AsyncSession,
    google: GoogleGateways,
    organization: Organization,
    user: User,
    design: SignatureDesign,
) -> ApplyOutcome:
    """Apply to me only: write the given (draft) design to the admin's own mailbox.

    Runs at once, not through the queue, so the admin gets an immediate answer.
    Nothing is published and nobody else is touched.

    It joins the organisation's mailbox writes like every queued job does
    (`_begin_write`), so it waits for a Disconnect that is under way and writes
    nothing once the domain is disconnected. Raises Disconnected in that case.
    It also takes the mailbox's own turn (`_lock_mailbox`), like every queued job.
    """
    employee = (
        await session.execute(
            select(Employee).where(Employee.org_id == organization.id, Employee.email == user.email)
        )
    ).scalar_one_or_none()
    if employee is None or employee.status == EmployeeStatus.REMOVED:
        raise NotInDirectory
    if not employee.excluded and employee.is_active:
        covered = await session.execute(
            select(Employee.id).where(Employee.id == employee.id, *_eligible(organization.id))
        )
        if covered.scalar_one_or_none() is None:
            raise OverPlanLimit

    # So the test mail carries real tracked links, and a click can be tried out.
    await ensure_tracked_links(session, organization, design)

    deployment = Deployment(
        id=uuid.uuid4(),
        org_id=organization.id,
        trigger=DeploymentTrigger.TEST,
        created_by=user.id,
        total=1,
        status=DeploymentStatus.RUNNING,
    )
    session.add(deployment)
    session.add(DeploymentItem(deployment_id=deployment.id, employee_id=employee.id))
    await session.commit()

    # From here until `_apply` commits, after its Gmail call, this holds the shared
    # write lock. The connection is read again under it: the copy this request
    # started with may be from before a Disconnect.
    connected = await _begin_write(session, organization.id)
    if connected is None:
        deployment.status = DeploymentStatus.FAILED
        deployment.finished_at = datetime.now(UTC)
        await session.commit()
        raise Disconnected
    await _lock_mailbox(session, employee)
    return await _apply(
        session,
        google,
        connected,
        employee,
        design,
        deployment.id,
        force=True,
        final_attempt=True,  # no retries here: report a temporary failure straight away
    )


# --- Automatic updates ----------------------------------------------------------------


async def organizations_to_sync(session: AsyncSession) -> list[uuid.UUID]:
    result = await session.execute(
        select(Organization.id).where(Organization.status == OrgStatus.CONNECTED)
    )
    return list(result.scalars())


async def organizations_to_enforce(session: AsyncSession) -> list[Organization]:
    """Connected organisations with a live signature and daily enforcement switched on."""
    result = await session.execute(
        select(Organization)
        .join(Signature, Signature.org_id == Organization.id)
        .where(
            Organization.status == OrgStatus.CONNECTED,
            Organization.daily_enforce.is_(True),
            Signature.published_design.is_not(None),
        )
    )
    return list(result.scalars())
