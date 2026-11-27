"""Progress and results of applying the signature."""

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import (
    ApplyStatus,
    Deployment,
    DeploymentTrigger,
    Organization,
    User,
)
from app.services import deploy as deploy_service
from app.services.deploy import (
    FAIL_NOT_REMOVED,
    SKIP_CHANGED,
    DeploymentInProgress,
    NothingPublished,
)
from app.tasks.deploy import start_deployment, start_removal
from app.web.deps import current_org, require_member
from app.web.templating import templates

router = APIRouter()

TRIGGER_LABELS = {
    DeploymentTrigger.MANUAL: "Apply to everyone",
    DeploymentTrigger.TEST: "Apply to me only",
    DeploymentTrigger.SYNC: "Automatic update",
    DeploymentTrigger.ENFORCE: "Daily re-apply",
    DeploymentTrigger.PLAN_CHANGE: "Plan change",
    DeploymentTrigger.REMOVE: "Remove from everyone",
}


async def _deployment(
    session: AsyncSession, organization: Organization, deployment_id: uuid.UUID
) -> Deployment:
    await deploy_service.expire_stale_deployments(session, organization.id)
    deployment = await deploy_service.get_deployment(session, organization.id, deployment_id)
    if deployment is None:
        raise HTTPException(status_code=404)
    return deployment


NOT_REACHED = "This run stopped before it got to this mailbox"
NOT_REACHED_RESUMED = NOT_REACHED + ". FooterPilot carries on with it within the hour"


_REMOVAL_LABELS = {
    "left_alone": ("Left alone", SKIP_CHANGED),
    "failed": ("Failed", FAIL_NOT_REMOVED),
}


async def _removal_attention(
    session: AsyncSession, organization: Organization, deployment: Deployment
) -> list[dict[str, Any]]:
    """The mailboxes on this removal run's own list that still hold the signature
    because of what this run did (or did not do) with them. A mailbox that has been
    dealt with since, one way or another, is not listed. The two buttons under the
    list act on exactly these rows: "Try again" on the retryable ones, the override
    on the overridable ones."""
    rows = []
    for row in await deploy_service.unfinished_in(session, organization.id, deployment.id):
        if row.kind == "not_reached":
            label = "Not reached"
            reason = NOT_REACHED if row.item.forced else NOT_REACHED_RESUMED
        else:
            label, reason = _REMOVAL_LABELS[row.kind]
        rows.append(
            {
                "employee": row.employee,
                "kind": row.kind,
                "label": label,
                "reason": reason,
                "retryable": row.retryable,
                "overridable": row.overridable,
            }
        )
    return rows


async def _status_context(
    session: AsyncSession, organization: Organization, deployment: Deployment
) -> dict[str, Any]:
    removing = deployment.trigger == DeploymentTrigger.REMOVE
    left_alone = 0
    if deployment.in_progress:
        attention = []
    elif removing:
        attention = await _removal_attention(session, organization, deployment)
        # The mailboxes an override from this page would act on: exactly these.
        left_alone = sum(1 for row in attention if row["overridable"])
    else:
        attention = [
            {
                "employee": employee,
                "kind": "failed" if employee.apply_status == ApplyStatus.FAILED else "skipped",
                "label": "Failed" if employee.apply_status == ApplyStatus.FAILED else "Skipped",
                "reason": employee.apply_error,
                "retryable": employee.apply_status == ApplyStatus.FAILED,
            }
            for employee in await deploy_service.employees_needing_attention(
                session, organization.id
            )
        ]
    return {
        "deployment": deployment,
        "removing": removing,
        "trigger_label": TRIGGER_LABELS.get(deployment.trigger, deployment.trigger),
        "percent": round(100 * deployment.processed / deployment.total)
        if deployment.total
        else 100,
        "attention": attention,
        "can_retry": any(row["retryable"] for row in attention),
        "left_alone": left_alone,
    }


@router.get("/app/deployments/{deployment_id}", response_class=HTMLResponse)
async def deployment_page(
    request: Request,
    deployment_id: uuid.UUID,
    organization: Organization = Depends(current_org),
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    deployment = await _deployment(session, organization, deployment_id)
    context = await _status_context(session, organization, deployment)
    context.update(user=user, organization=organization)
    return templates.TemplateResponse(request, "app/deployment.html", context)


@router.get("/app/deployments/{deployment_id}/status", response_class=HTMLResponse)
async def deployment_status(
    request: Request,
    deployment_id: uuid.UUID,
    organization: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Polled every two seconds while the deployment runs."""
    deployment = await _deployment(session, organization, deployment_id)
    context = await _status_context(session, organization, deployment)
    return templates.TemplateResponse(request, "app/_deployment_status.html", context)


@router.post("/app/deployments/retry-failed")
async def retry_failed(
    organization: Organization = Depends(current_org),
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Try again for the employees whose latest attempt failed."""
    attention = await deploy_service.employees_needing_attention(session, organization.id)
    failed = {e.id for e in attention if e.apply_status == ApplyStatus.FAILED}
    if not failed:
        raise HTTPException(status_code=409, detail="Nothing to retry")
    try:
        deployment = await start_deployment(
            session,
            organization,
            DeploymentTrigger.MANUAL,
            created_by=user.id,
            employee_ids=failed,
            force=True,
        )
    except (DeploymentInProgress, NothingPublished) as error:
        raise HTTPException(status_code=409, detail="Cannot retry right now") from error
    return Response(status_code=200, headers={"HX-Redirect": f"/app/deployments/{deployment.id}"})


@router.post("/app/deployments/{deployment_id}/remove-left-alone")
async def remove_left_alone(
    deployment_id: uuid.UUID,
    organization: Organization = Depends(current_org),  # needs the connection to Google
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """The admin's override: remove the signature from the mailboxes that this run
    left alone because the person had changed it. Those mailboxes and no others:
    the list is worked out here from the run itself, never taken from the request.
    """
    deployment = await _deployment(session, organization, deployment_id)
    if deployment.trigger != DeploymentTrigger.REMOVE:
        raise HTTPException(status_code=404)
    if not await deploy_service.left_alone_in(session, organization.id, deployment.id):
        raise HTTPException(status_code=409, detail="Nothing to remove")
    try:
        override = await start_removal(
            session, organization, created_by=user.id, left_alone_of=deployment.id
        )
    except DeploymentInProgress as error:
        running = await deploy_service.deployment_in_progress(session, organization.id)
        if running is None:
            raise HTTPException(status_code=409, detail="Cannot remove right now") from error
        return Response(status_code=200, headers={"HX-Redirect": f"/app/deployments/{running.id}"})
    return Response(status_code=200, headers={"HX-Redirect": f"/app/deployments/{override.id}"})


@router.post("/app/deployments/{deployment_id}/retry-removal")
async def retry_removal(
    deployment_id: uuid.UUID,
    organization: Organization = Depends(current_org),  # needs the connection to Google
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """ "Try again" on a removal's page: once more for the mailboxes this run failed
    on or never reached, and for no others. The design is left as it is, and a
    signature the person has changed is still left alone.
    """
    deployment = await _deployment(session, organization, deployment_id)
    if deployment.trigger != DeploymentTrigger.REMOVE:
        raise HTTPException(status_code=404)
    if not await deploy_service.retryable_in(session, organization.id, deployment.id):
        raise HTTPException(status_code=409, detail="Nothing to retry")
    try:
        retry = await start_removal(
            session, organization, created_by=user.id, retry_of=deployment.id
        )
    except DeploymentInProgress as error:
        running = await deploy_service.deployment_in_progress(session, organization.id)
        if running is None:
            raise HTTPException(status_code=409, detail="Cannot retry right now") from error
        return Response(status_code=200, headers={"HX-Redirect": f"/app/deployments/{running.id}"})
    return Response(status_code=200, headers={"HX-Redirect": f"/app/deployments/{retry.id}"})
