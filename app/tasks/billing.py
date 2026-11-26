"""What follows from billing: updating signatures after a plan change, and the daily check."""

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.base import BillingError, BillingGateway
from app.db import Database
from app.models import Deployment, DeploymentTrigger, Organization
from app.services import billing as billing_service
from app.services import plans
from app.services.deploy import NothingPublished
from app.tasks.deploy import start_deployment

logger = logging.getLogger(__name__)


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
            # Webhooks normally keep us current. This catches one that never arrived,
            # repeats the retirement of an older subscription if that failed, and
            # ends the paid plan when time that was paid for has run out.
            if await billing_service.refresh(session, gateway, organization):
                await apply_plan_change(session, organization)
                return "changed"
            return "unchanged"
        except billing_service.NoSubscription:
            return "unchanged"
        except BillingError:
            logger.warning("billing check failed org_id=%s", org_id, exc_info=True)
            return "unreachable"


async def reconcile_all(db: Database, gateway: BillingGateway) -> dict[str, int]:
    """Daily: every organisation Razorpay may still charge is checked, one by one."""
    async with db.session() as session:
        org_ids = await billing_service.organisations_to_reconcile(session)
    outcomes: dict[str, int] = {}
    for org_id in org_ids:
        outcome = await reconcile_org(db, gateway, org_id)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    logger.info("daily billing check organisations=%s outcomes=%s", len(org_ids), outcomes)
    return outcomes
