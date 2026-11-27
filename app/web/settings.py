"""Organisation settings, and the ways to leave: removing the signature from every
mailbox, disconnecting the domain and deleting the account."""

import logging

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing import get_billing
from app.billing.base import BillingError, BillingGateway
from app.config import get_settings
from app.db import get_session
from app.models import Deployment, DeploymentTrigger, Organization, Plan, User
from app.services import deploy as deploy_service
from app.services import offboarding
from app.services import signatures as signature_service
from app.services.deploy import DeploymentInProgress
from app.signatures.schema import SignatureDesign
from app.tasks.deploy import start_deployment, start_removal
from app.tasks.offboarding import request_sweep
from app.web.deps import APP_HOME_PATH, current_org, require_member, require_set_up_org
from app.web.templating import templates

router = APIRouter()
logger = logging.getLogger(__name__)

NAME_MAX_LENGTH = 120

# Shown when the account could not be deleted because a subscription is still open.
DELETE_BLOCKED_BY_BILLING = (
    "Your subscription could not be cancelled just now, so nothing was deleted and "
    "nothing has changed. Please try again in a few minutes."
)


REMOVE_BLOCKED_BY_RUN = (
    "Signatures are being written to mailboxes right now. Wait for that to finish, "
    "then remove them."
)


async def _page(
    request: Request,
    session: AsyncSession,
    user: User,
    organization: Organization,
    *,
    saved: bool = False,
    deployment: Deployment | None = None,
    errors: dict[str, str] | None = None,
    name_value: str | None = None,
    running: Deployment | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    settings = get_settings()
    signature = await signature_service.get_signature(session, organization.id)
    context = {
        # Mailboxes that hold a signature FooterPilot wrote, and whether one is live
        # (and so would be applied to new people).
        "signed_count": await deploy_service.count_with_signature(session, organization.id),
        # Of those: signatures a removal left alone because the person had changed them.
        "left_alone_count": await deploy_service.count_left_alone(session, organization.id),
        "is_live": signature is not None and signature.published_design is not None,
        "running": running,
        "user": user,
        "organization": organization,
        "saved": saved,
        "deployment": deployment,
        "errors": errors or {},
        "name_value": organization.name if name_value is None else name_value,
        "tracking_is_public": settings.tracking_is_public,
        "is_paid": organization.plan == Plan.PAID,
    }
    return templates.TemplateResponse(
        request, "app/settings.html", context, status_code=status_code
    )


# Settings stay reachable while the domain is disconnected: that is when an admin is
# most likely to want to delete the account.
@router.get("/app/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    organization: Organization = Depends(require_set_up_org),
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    return await _page(request, session, user, organization)


async def _apply_tracking_change(
    session: AsyncSession, organization: Organization
) -> Deployment | None:
    """Rewrite every mailbox after click counting was switched on or off.

    The links in a signature differ between the two, so each mailbox needs the other
    version. Nothing happens while no signature is live, or while the domain is
    disconnected (reconnecting does not rewrite mailboxes; the next change does).
    """
    if not organization.is_connected:
        return None
    signature = await signature_service.get_signature(session, organization.id)
    if signature is None or signature.published_design is None:
        return None
    design = SignatureDesign.model_validate(signature.published_design)
    await deploy_service.ensure_tracked_links(session, organization, design)
    # An automatic update, so it can run beside an "Apply to everyone" already under
    # way: each mailbox is still only written by one job at a time.
    return await start_deployment(session, organization, DeploymentTrigger.SYNC)


@router.post("/app/settings", response_class=HTMLResponse)
async def save_settings(
    request: Request,
    organization: Organization = Depends(require_set_up_org),
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    form = await request.form()
    raw_name = form.get("name")
    if isinstance(raw_name, str):  # absent when only the switches are posted
        name = " ".join(raw_name.split())
        if not name:
            error = "Enter your organisation's name."
        elif len(name) > NAME_MAX_LENGTH:
            error = f"Use {NAME_MAX_LENGTH} characters or fewer."
        else:
            error = None
        if error:
            # Nothing is saved. The name comes back as typed, with the reason.
            return await _page(
                request,
                session,
                user,
                organization,
                errors={"name": error},
                name_value=raw_name,
                status_code=422,
            )
        organization.name = name

    # An unticked checkbox is absent from the form.
    organization.daily_enforce = "daily_enforce" in form
    tracking = "tracking_enabled" in form
    tracking_changed = tracking != organization.tracking_enabled
    organization.tracking_enabled = tracking
    await session.commit()

    deployment = await _apply_tracking_change(session, organization) if tracking_changed else None
    return await _page(request, session, user, organization, saved=True, deployment=deployment)


@router.post("/app/settings/remove-signatures")
async def remove_signatures(
    request: Request,
    organization: Organization = Depends(current_org),  # needs the connection to Google
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Take the signature offline and remove it from every mailbox that has it.

    A signature the person has changed is always left alone here. Overriding that
    is a separate, confirmed action on the run's own page, for the mailboxes listed
    there (`/app/deployments/{id}/remove-left-alone`).
    """
    htmx = bool(request.headers.get("HX-Request"))
    try:
        deployment = await start_removal(session, organization, created_by=user.id)
    except DeploymentInProgress:
        running = await deploy_service.deployment_in_progress(session, organization.id)
        if htmx and running is not None:
            # "Try again" on a progress page: show the run that is in the way.
            return Response(
                status_code=200, headers={"HX-Redirect": f"/app/deployments/{running.id}"}
            )
        return await _page(
            request,
            session,
            user,
            organization,
            errors={"remove": REMOVE_BLOCKED_BY_RUN},
            running=running,
            status_code=409,
        )
    progress = f"/app/deployments/{deployment.id}"
    if htmx:
        return Response(status_code=200, headers={"HX-Redirect": progress})
    return RedirectResponse(progress, status_code=303)


@router.post("/app/settings/disconnect")
async def disconnect(
    organization: Organization = Depends(require_set_up_org),
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
) -> Response:
    drained = True
    if organization.is_connected:
        drained = await offboarding.disconnect(session, organization)
    # The dashboard explains the disconnected state and offers to reconnect. It also
    # says whether every write has stopped, or a few may still be finishing.
    state = "stopped" if drained else "finishing"
    return RedirectResponse(f"{APP_HOME_PATH}?disconnected={state}", status_code=303)


@router.post("/app/settings/delete", response_class=HTMLResponse)
async def delete_account(
    request: Request,
    confirm: str = Form(""),
    organization: Organization = Depends(require_set_up_org),
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> HTMLResponse:
    domain = organization.domain
    if confirm.strip().lower() != domain.lower():
        error = f"Type {domain} exactly to confirm."
        return await _page(
            request, session, user, organization, errors={"delete": error}, status_code=422
        )
    try:
        await offboarding.delete_account(session, gateway, organization)
    except BillingError:
        logger.warning("account not deleted: billing unreachable org_id=%s", organization.id)
        return await _page(
            request,
            session,
            user,
            organization,
            errors={"delete": DELETE_BLOCKED_BY_BILLING},
            status_code=502,
        )
    request.session.clear()
    try:
        # Removing the stored images is on record with the deletion, and the worker
        # gets to it within ten minutes whatever happens here. This only makes it
        # happen straight away.
        await request_sweep()
    except Exception:
        logger.warning("file sweep not requested; the scheduled one will do it", exc_info=True)
    return templates.TemplateResponse(request, "public/account_deleted.html", {"domain": domain})
