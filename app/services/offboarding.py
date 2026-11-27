"""Leaving FooterPilot: disconnecting a domain, and deleting an account.

Neither touches a mailbox. Signatures already in Gmail stay exactly as they are;
Google offers no way to take them back in bulk, and an admin who wants them gone
excludes people on the Employees page first.
"""

import logging

from sqlalchemy import delete, func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.base import BillingGateway
from app.models import (
    CheckoutAttempt,
    Deployment,
    DeploymentStatus,
    Organization,
    OrgStatus,
    PendingFileRemoval,
)
from app.services import billing as billing_service
from app.services import deploy as deploy_service
from app.services.deploy import IN_PROGRESS

logger = logging.getLogger(__name__)


def storage_prefix(organization: Organization) -> str:
    """The folder that holds every file stored for an organisation."""
    return f"orgs/{organization.id}/"


async def disconnect(session: AsyncSession, organization: Organization) -> bool:
    """Stop reading the directory and writing signatures for this organisation.

    Returns True when no mailbox write can happen from here on: this waits for the
    few writes that were already talking to Gmail (`deploy_service.lock_out_writes`)
    and shuts the door behind them. Returns False if they were still going after the
    wait; new work is stopped all the same, and those few may finish.

    The hourly sync and the daily re-apply only look at connected organisations, and
    every mailbox job checks the connection before it writes. The account, its
    design and its plan are kept, and verifying again in the setup wizard reconnects
    it. The admin removes FooterPilot's access itself in the Google Admin console.
    """
    org_id = organization.id
    drained = await deploy_service.lock_out_writes(session, org_id)
    await session.execute(
        update(Organization).where(Organization.id == org_id).values(status=OrgStatus.DISCONNECTED)
    )
    await session.execute(
        update(Deployment)
        .where(Deployment.org_id == org_id, Deployment.status.in_(IN_PROGRESS))
        .values(status=DeploymentStatus.FAILED, finished_at=func.now())
    )
    await session.commit()
    logger.info("organisation disconnected by its admin org_id=%s drained=%s", org_id, drained)
    return drained


async def delete_account(
    session: AsyncSession, gateway: BillingGateway, organization: Organization
) -> None:
    """Remove an organisation and everything stored for it.

    1. Every subscription is cancelled at Razorpay, and Razorpay must confirm each
       one. If one is not confirmed, BillingError is raised and nothing is deleted.
       The organisation's billing lock is held from here to the end, so no checkout
       can be started in between.
    2. In one transaction: the organisation's row is deleted (every table that
       belongs to it goes with it through the database's own cascade), and a record
       is written that its stored images must be removed.
    3. The worker removes the images, and keeps at it until it has (`sweep_files`
       in `app/tasks/offboarding.py`). Because the record is saved together with
       the deletion, nothing can go wrong in between that would leave the images
       behind for good.

    Razorpay's own records and the stored webhook events (`billing_events`, which
    hold a subscription's state and no names, addresses or payment details) are
    kept as the record of payments.

    One more thing can stay behind for a while: a checkout attempt that was sent to
    Razorpay and for which no subscription is on record. It holds an id, a number
    of seats and times, and no longer says whose it was. The worker asks Razorpay
    about it until the subscription is cancelled or can no longer be approved,
    keeps it three more days in case an event about it still arrives, and then
    deletes it (`billing.settle_orphans`).
    """
    await billing_service.close_all(session, gateway, organization)

    org_id, domain, prefix = organization.id, organization.domain, storage_prefix(organization)
    await session.execute(
        # Those that are settled for good: never sent, or their subscription is on
        # record (and was cancelled just now with the others).
        delete(CheckoutAttempt).where(
            CheckoutAttempt.org_id == org_id,
            CheckoutAttempt.resolved_at.is_not(None),
            or_(
                CheckoutAttempt.sent_at.is_(None),
                CheckoutAttempt.razorpay_subscription_id.is_not(None),
            ),
        )
    )
    session.add(PendingFileRemoval(prefix=prefix))
    await session.execute(delete(Organization).where(Organization.id == org_id))
    await session.commit()
    logger.info("account deleted org_id=%s domain=%s", org_id, domain)
