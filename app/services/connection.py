"""Connecting an organisation to its Google Workspace domain.

Ownership rule: an organisation has no owner until someone proves, through this check,
that the customer's super admin authorised FooterPilot and that they are that admin.
That person becomes the owner. Nobody else from the domain gets access afterwards.
"""

import logging
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.google.base import (
    GoogleGateways,
    GoogleUnavailableError,
    NotAdminError,
    NotAuthorizedError,
)
from app.models import Organization, OrgStatus, User

logger = logging.getLogger(__name__)


class VerifyResult(StrEnum):
    CONNECTED = "connected"
    NOT_AUTHORIZED = "not_authorized"  # delegation missing or scopes do not match
    NOT_ADMIN = "not_admin"
    UNAVAILABLE = "unavailable"
    # The domain now belongs to a different Google Workspace account than the one
    # this organisation was connected to.
    WRONG_WORKSPACE = "wrong_workspace"
    ALREADY_OWNED = "already_owned"  # someone else connected this domain first


def _owned_by_someone_else(organization: Organization, user: User) -> bool:
    """An owner exists, and it is not this Google account. That includes this very
    user row when it has since been bound to a different Google account."""
    return organization.owner_user_id is not None and not user.owns(organization)


async def verify_connection(
    session: AsyncSession, google: GoogleGateways, user: User, *, take_over: bool = False
) -> VerifyResult:
    """Prove that `user` is a super admin of a domain that authorised FooterPilot, and
    make them the organisation's owner.

    With `take_over`, an organisation that already has another owner changes hands.
    The proof is the same one the first owner gave, so this is how ownership moves
    when the first owner has left the company. The earlier owner loses access at
    once: every request checks who the owner is.
    """
    org_id = user.org_id
    if not take_over and _owned_by_someone_else(user.organization, user):
        return VerifyResult.ALREADY_OWNED

    try:
        admin = await google.directory.verify_admin(user.email)
        await google.gmail.verify_access(user.email)
    except NotAuthorizedError:
        logger.info("verification failed: not authorised org_id=%s", org_id)
        return VerifyResult.NOT_AUTHORIZED
    except NotAdminError:
        logger.info("verification failed: not an admin org_id=%s user_id=%s", org_id, user.id)
        return VerifyResult.NOT_ADMIN
    except GoogleUnavailableError as error:
        logger.warning("verification failed: google unavailable org_id=%s error=%s", org_id, error)
        return VerifyResult.UNAVAILABLE

    # Lock the row and re-check: two admins may be verifying at the same moment.
    organization = (
        await session.execute(
            select(Organization)
            .where(Organization.id == org_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    owned_by_someone_else = _owned_by_someone_else(organization, user)
    if not take_over and owned_by_someone_else:
        await session.commit()  # nothing was changed; this only lets the row lock go
        return VerifyResult.ALREADY_OWNED
    if owned_by_someone_else:
        # Ownership moves only within the Workspace account it was connected to.
        if organization.google_customer_id not in (None, admin.customer_id):
            await session.commit()  # nothing was changed; this only lets the row lock go
            logger.warning("take-over refused: another workspace account org_id=%s", org_id)
            return VerifyResult.WRONG_WORKSPACE
        logger.warning(
            "ownership taken over org_id=%s from_user_id=%s to_user_id=%s",
            org_id,
            organization.owner_user_id,
            user.id,
        )

    organization.owner_user_id = user.id
    organization.owner_google_sub = user.google_sub
    organization.google_customer_id = admin.customer_id
    organization.status = OrgStatus.CONNECTED
    if organization.connected_at is None:
        organization.connected_at = datetime.now(UTC)
    await session.commit()
    logger.info("organisation connected org_id=%s owner_user_id=%s", org_id, user.id)
    return VerifyResult.CONNECTED
