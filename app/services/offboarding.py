"""Leaving FooterPilot: disconnecting a domain, and deleting an account.

Neither touches a mailbox. Signatures already in Gmail stay exactly as they are;
Google offers no way to take them back in bulk, and an admin who wants them gone
excludes people on the Employees page first.
"""

import logging

from sqlalchemy import delete, func, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.base import BillingGateway
from app.models import Deployment, DeploymentStatus, Organization, OrgStatus
from app.services import billing as billing_service
from app.services.deploy import IN_PROGRESS
from app.storage import Storage

logger = logging.getLogger(__name__)


def storage_prefix(organization: Organization) -> str:
    """The folder that holds every file stored for an organisation."""
    return f"orgs/{organization.id}/"


async def disconnect(session: AsyncSession, organization: Organization) -> None:
    """Stop reading the directory and writing signatures for this organisation.

    The hourly sync and the daily re-apply only look at connected organisations, and
    a mailbox job stops when its deployment is no longer in progress, so marking
    both is enough. The account, its design and its plan are kept, and verifying
    again in the setup wizard reconnects it. The admin removes FooterPilot's access
    itself in the Google Admin console.
    """
    organization.status = OrgStatus.DISCONNECTED
    await session.execute(
        update(Deployment)
        .where(Deployment.org_id == organization.id, Deployment.status.in_(IN_PROGRESS))
        .values(status=DeploymentStatus.FAILED, finished_at=func.now())
    )
    await session.commit()
    logger.info("organisation disconnected by its admin org_id=%s", organization.id)


async def delete_account(
    session: AsyncSession, gateway: BillingGateway, storage: Storage, organization: Organization
) -> None:
    """Remove an organisation and everything stored for it.

    In this order, so that a failure never leaves a customer paying for an account
    that no longer exists:

    1. Every subscription is cancelled at Razorpay. If one cannot be, BillingError
       is raised and nothing is deleted.
    2. The organisation's row is deleted. Every table that belongs to it goes with
       it (users, employees, design, banners, links, clicks, deployments,
       subscriptions) through the database's own cascade.
    3. Its stored images are removed. If that fails the account is still gone; the
       failure is logged with the folder name so the files can be removed by hand.

    Razorpay's own records and the stored webhook events (`billing_events`, which
    hold a subscription's state and no names, addresses or payment details) are
    kept as the record of payments.
    """
    await billing_service.close_all(session, gateway, organization)

    org_id, domain, prefix = organization.id, organization.domain, storage_prefix(organization)
    await session.execute(delete(Organization).where(Organization.id == org_id))
    await session.commit()
    logger.info("account deleted org_id=%s domain=%s", org_id, domain)

    try:
        removed = await storage.delete_prefix(prefix)
    except Exception:
        logger.exception("stored files not removed after account deletion prefix=%s", prefix)
    else:
        logger.info("stored files removed org_id=%s files=%s", org_id, removed)
