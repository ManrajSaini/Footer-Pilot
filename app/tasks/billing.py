"""What follows from billing: applying webhook events, updating signatures after a
plan change, finishing cancellations that failed, and the daily check."""

import contextlib
import logging
import uuid

from procrastinate import JobContext, RetryStrategy, exceptions
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.base import BillingError, BillingGateway
from app.db import Database
from app.models import Deployment, DeploymentTrigger, Organization
from app.services import billing as billing_service
from app.services import plans
from app.services.deploy import NothingPublished
from app.tasks import procrastinate_app
from app.tasks.context import get_context
from app.tasks.deploy import start_deployment

logger = logging.getLogger(__name__)

BILLING_QUEUE = "billing"
# Every ten minutes for six hours; the daily check carries on after that.
SETTLE_EVERY = 600  # seconds
SETTLE_ATTEMPTS = 36


class StillUnsettled(Exception):
    """Razorpay still holds a subscription that should have been cancelled."""


async def apply_plan_change(session: AsyncSession, organization: Organization) -> Deployment | None:
    """After the plan or the number of seats changed: update who is covered and
    rewrite the signatures.

    Going paid removes the "Powered by" link and brings in everyone the seats cover.
    More seats bring in people who were over the limit. Going free adds the link back
    for those the free plan covers. Anyone left over the limit is marked as such and
    their mailbox is left as it is.
    """
    await plans.refresh_coverage(session, organization)
    if not organization.is_connected:
        return None
    try:
        return await start_deployment(session, organization, DeploymentTrigger.PLAN_CHANGE)
    except NothingPublished:
        return None  # nothing is in any mailbox yet


async def reconcile_org(db: Database, gateway: BillingGateway, org_id: uuid.UUID) -> str:
    """Check one organisation's subscriptions against Razorpay.

    Returns "changed", "unchanged", or "unreachable" when Razorpay could not be asked.
    """
    async with db.session() as session:
        organization = await session.get(Organization, org_id)
        if organization is None:
            return "unchanged"
        try:
            # A checkout whose answer from Razorpay never got saved: ask what became
            # of it, so a subscription nobody has on record is found and cancelled.
            await billing_service.settle_attempts(session, gateway, organization)
            # Webhooks normally keep us current. This catches one that never arrived,
            # repeats the retirement of an older subscription if that failed, and
            # ends the paid plan when time that was paid for has run out.
            if await billing_service.refresh(session, gateway, organization):
                await apply_plan_change(session, organization)
                outcome = "changed"
            else:
                outcome = "unchanged"
        except (billing_service.NoSubscription, billing_service.OrganizationGone):
            return "unchanged"
        except BillingError:
            logger.warning("billing check failed org_id=%s", org_id, exc_info=True)
            await session.rollback()
            outcome = "unreachable"
        # Whatever came of it: if an older subscription is still not retired and a
        # charge is close, say so where it will be seen.
        await _warn_if_charge_is_near(session, org_id)
        return outcome


async def settle_open_attempts(db: Database, gateway: BillingGateway) -> int:
    """Every ten minutes: ask Razorpay about each checkout attempt that was sent and
    never answered, so that a subscription nobody has on record is found and
    cancelled soon after it shows up, and not only at the next checkout. Returns
    how many organisations were looked at."""
    async with db.session() as session:
        org_ids = await billing_service.open_attempt_orgs(session)
    for org_id in org_ids:
        async with db.session() as session:
            organization = await session.get(Organization, org_id)
            if organization is None:
                continue
            try:
                changed = await billing_service.settle_attempts(session, gateway, organization)
            except billing_service.OrganizationGone:
                continue
            await follow_up(session, organization, changed)
    async with db.session() as session:
        left = await billing_service.settle_orphans(session, gateway)
    if org_ids or left:
        logger.info("checkout attempts looked at organisations=%s orphans=%s", len(org_ids), left)
    return len(org_ids)


async def reconcile_all(db: Database, gateway: BillingGateway) -> dict[str, int]:
    """Daily: every organisation Razorpay may still charge is checked, one by one."""
    async with db.session() as session:
        org_ids = await billing_service.organisations_to_reconcile(session)
    outcomes: dict[str, int] = {}
    for org_id in org_ids:
        outcome = await reconcile_org(db, gateway, org_id)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    async with db.session() as session:
        lost = await billing_service.unprocessed_event_ids(session)
    for event_row_id in lost:
        await queue_event(event_row_id)
    logger.info(
        "daily billing check organisations=%s outcomes=%s events_requeued=%s",
        len(org_ids),
        outcomes,
        len(lost),
    )
    return outcomes


# --- Webhook events -------------------------------------------------------------------


async def queue_event(event_row_id: uuid.UUID) -> None:
    """Hand a stored webhook event to the worker. Safe to call again for the same event."""
    with contextlib.suppress(exceptions.AlreadyEnqueued):
        await process_event_task.configure(
            queueing_lock=f"billing-event:{event_row_id}"
        ).defer_async(event_id=str(event_row_id))


async def process_event(db: Database, gateway: BillingGateway, event_row_id: uuid.UUID) -> str:
    """Apply one stored event and do what follows from it. Returns the outcome."""
    async with db.session() as session:
        received = await billing_service.process_event(session, gateway, event_row_id)
        if received.org_id is not None:
            organization = await session.get(Organization, received.org_id)
            await follow_up(session, organization, received.plan_changed is not None)
        return received.outcome


@procrastinate_app.task(
    name="billing.process_event",
    queue=BILLING_QUEUE,
    # The queue library computes wait + exponential_wait ** (tries so far + 1):
    # 7, 9, 13, 21, 37, 69 and 133 seconds here. Never a larger base: 30 would
    # mean 30 seconds, then 15 minutes, then 7.5 hours, then 9 days.
    retry=RetryStrategy(max_attempts=7, wait=5, exponential_wait=2),
)
async def process_event_task(event_id: str) -> None:
    context = get_context()
    if context.billing is not None:
        await process_event(context.db, context.billing, uuid.UUID(event_id))


# --- After any change -----------------------------------------------------------------


async def follow_up(session: AsyncSession, organization: Organization, changed: bool) -> None:
    """What every billing action ends with.

    If the plan or the seats changed, the signatures are brought into line. If
    Razorpay still holds a subscription that should have been cancelled, the worker
    is asked to keep trying.
    """
    if changed:
        try:
            await apply_plan_change(session, organization)
        except Exception:
            # The plan is saved. The hourly check brings the signatures into line.
            logger.exception("signatures not updated after a plan change")
            await session.rollback()
    if await billing_service.unsettled(session, organization.id):
        await request_settle(organization.id)
        await _warn_if_charge_is_near(session, organization.id)


async def _warn_if_charge_is_near(session: AsyncSession, org_id: uuid.UUID) -> None:
    if await billing_service.double_charge_near(session, org_id):
        # Someone has to look at this one: cancel the older subscription by hand in
        # Razorpay's dashboard before the charge, or refund it afterwards.
        logger.error("two subscriptions are about to be charged org_id=%s", org_id)


async def request_settle(org_id: uuid.UUID) -> None:
    with contextlib.suppress(exceptions.AlreadyEnqueued):
        await settle_task.configure(
            queueing_lock=f"billing-settle:{org_id}", schedule_in={"seconds": 60}
        ).defer_async(org_id=str(org_id))


async def settle(db: Database, gateway: BillingGateway, org_id: uuid.UUID) -> bool:
    """Ask Razorpay again and finish what could not be cancelled. True when settled."""
    await reconcile_org(db, gateway, org_id)
    async with db.session() as session:
        return not await billing_service.unsettled(session, org_id)


@procrastinate_app.task(
    name="billing.settle",
    queue=BILLING_QUEUE,
    pass_context=True,
    retry=RetryStrategy(
        max_attempts=SETTLE_ATTEMPTS - 1, wait=SETTLE_EVERY, retry_exceptions={StillUnsettled}
    ),
)
async def settle_task(context: JobContext, org_id: str) -> None:
    services = get_context()
    if services.billing is None:
        return
    if await settle(services.db, services.billing, uuid.UUID(org_id)):
        return
    if context.job.attempts >= SETTLE_ATTEMPTS - 1:
        # Reported as an error: this customer may be charged for two subscriptions.
        logger.error("an older subscription is still not cancelled org_id=%s", org_id)
        return
    raise StillUnsettled(org_id)
