"""The setup wizard: authorise FooterPilot in the Admin console, then verify."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.google import get_google
from app.google.base import ADMIN_CONSOLE_DELEGATION_URL, SCOPES, GoogleGateways
from app.models import Organization, User
from app.services import accounts
from app.services.connection import VerifyResult, verify_connection
from app.tasks.sync import request_sync
from app.web.deps import (
    APP_HOME_PATH,
    AccessDenied,
    current_org,
    require_member,
    require_user,
)
from app.web.employees import sync_context
from app.web.templating import templates

router = APIRouter()

SETUP_SYNC_PATH = "/app/setup/sync"

# What the admin sees when verification fails: (title, explanation).
FAILURE_MESSAGES: dict[VerifyResult, tuple[str, str]] = {
    VerifyResult.NOT_AUTHORIZED: (
        "FooterPilot is not authorised yet",
        "Google has no matching entry for this Client ID with both scopes. Check that the "
        "Client ID was pasted exactly and that both scopes are in the list, separated by a "
        "comma. If you added it just now, wait a few minutes and try again: Google can take "
        "a little while to apply the change.",
    ),
    VerifyResult.NOT_ADMIN: (
        "This account is not a Workspace super admin",
        "Only a super admin can connect a domain. Sign out and sign in with a super admin "
        "account, or ask your Google Workspace admin to complete this step.",
    ),
    VerifyResult.WRONG_WORKSPACE: (
        "This domain has moved to another Google Workspace account",
        "FooterPilot was connected to a different Google Workspace account for this domain, "
        "so it cannot be taken over here. Please contact us and we will sort it out.",
    ),
    VerifyResult.UNAVAILABLE: (
        "The check with Google did not complete",
        "This is usually temporary. Please try again in a minute. If it keeps happening, "
        "contact us and we will look into it.",
    ),
}


@router.get("/app/setup", response_class=HTMLResponse)
async def setup(request: Request, user: User = Depends(require_member)) -> Response:
    if user.organization.is_connected:
        return RedirectResponse(APP_HOME_PATH, status_code=303)
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "app/setup.html",
        {
            "user": user,
            "organization": user.organization,
            "client_id": settings.google_dwd_client_id,
            "scopes": ",".join(SCOPES),
            "admin_console_url": ADMIN_CONSOLE_DELEGATION_URL,
            "setup_call_url": settings.setup_call_url,
        },
    )


@router.post("/app/setup/verify", response_class=HTMLResponse)
async def verify(
    request: Request,
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
    google: GoogleGateways = Depends(get_google),
) -> Response:
    result = await verify_connection(session, google, user)

    if result is VerifyResult.CONNECTED:
        # Start reading the directory straight away; step 4 shows the progress.
        await request_sync(session, user.organization)
        if request.headers.get("HX-Request"):
            return Response(status_code=200, headers={"HX-Redirect": SETUP_SYNC_PATH})
        return RedirectResponse(SETUP_SYNC_PATH, status_code=303)

    if result is VerifyResult.ALREADY_OWNED:
        raise AccessDenied(user, await accounts.owner_email(session, user.organization))

    title, explanation = FAILURE_MESSAGES[result]
    return templates.TemplateResponse(
        request,
        "app/_verify_result.html",
        {"title": title, "explanation": explanation, "user": user},
    )


@router.post("/app/setup/take-over", response_class=HTMLResponse)
async def take_over(
    request: Request,
    user: User = Depends(require_user),  # not a member yet: that is the point
    session: AsyncSession = Depends(get_session),
    google: GoogleGateways = Depends(get_google),
) -> Response:
    """Another super admin of the domain becomes the owner (the first one has left,
    for example). They prove it exactly as the first owner did."""
    organization = user.organization
    if organization.owner_user_id is None or user.owns(organization):
        return RedirectResponse(APP_HOME_PATH, status_code=303)

    result = await verify_connection(session, google, user, take_over=True)
    if result is VerifyResult.CONNECTED:
        return RedirectResponse(APP_HOME_PATH, status_code=303)

    title, explanation = FAILURE_MESSAGES[result]
    return templates.TemplateResponse(
        request,
        "app/already_setup.html",
        {
            "user": user,
            "owner_email": await accounts.owner_email(session, organization),
            "error": (title, explanation),
        },
        status_code=403,
    )


@router.get(SETUP_SYNC_PATH, response_class=HTMLResponse)
async def setup_sync(
    request: Request,
    organization: Organization = Depends(current_org),
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Step 4: the first directory sync."""
    context = await sync_context(session, organization, "setup")
    context["user"] = user
    return templates.TemplateResponse(request, "app/setup_sync.html", context)
