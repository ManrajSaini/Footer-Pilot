"""Development-only: play the part of Razorpay when BILLING_MODE=fake.

This router is only registered in fake billing mode, which Settings refuses when
ENV=production. Each button builds the webhook event Razorpay would send, signs it
with the fake's secret and passes it through the same `receive_event` the real
webhook uses, so the real handling code is what runs.
"""

import json
import secrets
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing import get_billing
from app.billing.base import BillingGateway, RemoteSubscription
from app.billing.fake import CYCLE, FAKE_WEBHOOK_SECRET, FakeBillingGateway, first_cycle, sign
from app.db import get_session
from app.models import Organization, Subscription, SubscriptionStatus
from app.services import billing as billing_service
from app.tasks.billing import apply_plan_change
from app.web.billing import BILLING_PATH
from app.web.deps import require_member, require_set_up_org

router = APIRouter(dependencies=[Depends(require_member)])

# Button value -> what it stands for on the billing page.
SIMULATIONS = {
    "cycle_ended": "The billing cycle ends",
    "charge_failed": "A renewal charge fails",
    "retries_exhausted": "The retries run out",
}


def _fake(gateway: BillingGateway) -> FakeBillingGateway:
    if not isinstance(gateway, FakeBillingGateway):
        raise HTTPException(status_code=404)
    return gateway


def _unix(moment: datetime | None) -> int | None:
    return int(moment.timestamp()) if moment else None


def _remote(subscription: Subscription, **changes: Any) -> RemoteSubscription:
    """What "Razorpay" holds for this row, with the given changes."""
    current = RemoteSubscription(
        id=subscription.razorpay_subscription_id,
        plan_id=subscription.razorpay_plan_id,
        status=subscription.status,
        quantity=subscription.quantity,
        current_start=subscription.current_start,
        current_end=subscription.current_end,
    )
    return replace(current, **changes)


async def _send(
    session: AsyncSession,
    gateway: FakeBillingGateway,
    organization: Organization,
    event: str,
    remote: RemoteSubscription,
) -> None:
    """Deliver one event the way Razorpay's webhook would."""
    gateway.put(remote)
    body = json.dumps(
        {
            "entity": "event",
            "event": event,
            "contains": ["subscription"],
            "created_at": int(datetime.now(UTC).timestamp()),
            "payload": {
                "subscription": {
                    "entity": {
                        "id": remote.id,
                        "entity": "subscription",
                        "plan_id": remote.plan_id,
                        "status": remote.status,
                        "quantity": remote.quantity,
                        "current_start": _unix(remote.current_start),
                        "current_end": _unix(remote.current_end),
                        "notes": {"org_id": str(organization.id)},
                    }
                }
            },
        }
    ).encode()
    received = await billing_service.receive_event(
        session, gateway, body, sign(FAKE_WEBHOOK_SECRET, body), f"evt_fake{secrets.token_hex(8)}"
    )
    if received.plan_changed is not None:
        await apply_plan_change(session, received.plan_changed)


def _done() -> Response:
    return Response(status_code=200, headers={"HX-Redirect": BILLING_PATH})


@router.post("/dev/billing/pay", response_class=HTMLResponse)
async def pay(
    organization: Organization = Depends(require_set_up_org),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> Response:
    """The simulated checkout's "Pay" button.

    A first purchase is authorised, activated and charged. A change of seats is only
    authorised: its billing starts when the running subscription's cycle ends.
    """
    fake = _fake(gateway)
    subscription = await billing_service.awaiting_payment(session, organization.id)
    if subscription is None:
        return _done()
    approved = _remote(subscription, status=SubscriptionStatus.AUTHENTICATED)
    await _send(session, fake, organization, "subscription.authenticated", approved)
    if subscription.starts_at is None:
        start, end = first_cycle()
        paid = replace(
            approved, status=SubscriptionStatus.ACTIVE, current_start=start, current_end=end
        )
        await _send(session, fake, organization, "subscription.activated", paid)
        await _send(session, fake, organization, "subscription.charged", paid)
    return _done()


@router.post("/dev/billing/simulate", response_class=HTMLResponse)
async def simulate(
    event: str = Form(),
    organization: Organization = Depends(require_set_up_org),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> Response:
    fake = _fake(gateway)
    if event not in SIMULATIONS:
        raise HTTPException(status_code=400, detail="Unknown simulation")
    view = await billing_service.overview(session, organization.id)
    current, upcoming = view.current, view.upcoming
    if current is None:
        raise HTTPException(status_code=409, detail="No subscription to simulate")
    live = current.status in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PENDING)

    if event in ("charge_failed", "retries_exhausted"):
        if not live:
            raise HTTPException(status_code=409, detail="No running subscription to charge")
        failing = event == "charge_failed"
        await _send(
            session,
            fake,
            organization,
            "subscription.pending" if failing else "subscription.halted",
            _remote(
                current,
                status=SubscriptionStatus.PENDING if failing else SubscriptionStatus.HALTED,
            ),
        )
        return _done()

    # The cycle ends.
    boundary = current.current_end or datetime.now(UTC).replace(microsecond=0)
    renewing = upcoming or (current if live else None)
    if renewing is not None:
        # The following subscription starts being billed, or the running one renews.
        await _send(
            session,
            fake,
            organization,
            "subscription.charged",
            _remote(
                renewing,
                status=SubscriptionStatus.ACTIVE,
                current_start=boundary,
                current_end=boundary + CYCLE,
            ),
        )
    else:
        # A cancelled plan: the time that was paid for runs out.
        current.paid_through = datetime.now(UTC)
        if await billing_service.settle(session, organization):
            await apply_plan_change(session, organization)
    return _done()
