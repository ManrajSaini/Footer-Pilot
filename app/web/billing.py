"""Pricing, the billing page, checkout and the Razorpay webhook.

Nothing here decides the plan, the seats or a price. Amounts are worked out on the
server from Razorpay's plan. The checkout's success message is only verified and then
followed by a question to Razorpay; the plan changes when Razorpay's answer, or its
signed webhook, says a subscription's state changed.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing import get_billing
from app.billing.base import BillingError, BillingGateway, BillingRefused, PlanPrice, money
from app.config import get_settings
from app.db import get_session
from app.models import Organization, Plan, SubscriptionStatus, User
from app.services import billing as billing_service
from app.services import plans
from app.services.billing import (
    InvalidEvent,
    InvalidSignature,
    NoSubscription,
    Quote,
    SeatsRefused,
)
from app.tasks.billing import follow_up, queue_event
from app.web.deps import require_member, require_set_up_org
from app.web.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter()

BILLING_PATH = "/app/billing"
WEBHOOK_PATH = "/webhooks/razorpay"
MAX_WEBHOOK_BYTES = 512 * 1024
# After a payment, how long the page keeps asking the provider whether it went through.
ACTIVATION_WINDOW = timedelta(minutes=10)

_UNREACHABLE = "The payment provider could not be reached. Please try again in a minute."


def _go(path: str = BILLING_PATH) -> Response:
    return Response(status_code=200, headers={"HX-Redirect": path})


def _action(request: Request, state: str, **context: Any) -> HTMLResponse:
    """The area under the plan card: an error, a price summary, or progress."""
    headers = context.pop("headers", None)
    return templates.TemplateResponse(
        request, "app/_billing_action.html", {"state": state, **context}, headers=headers
    )


def _quote_context(priced: Quote) -> dict[str, Any]:
    """A quote in the words and amounts the page shows."""
    currency = priced.price.currency
    return {
        "quote": priced,
        "seat_price": money(priced.price.amount, currency),
        "due_today": money(priced.due_today, currency),
        "per_cycle": money(priced.per_cycle, currency),
    }


def _seats(value: str) -> int:
    """The seats field as a number. Raises SeatsRefused for anything else."""
    value = value.strip()
    if not value.isascii() or not value.isdecimal():
        raise SeatsRefused("Enter the number of seats as a whole number.")
    return int(value[:9])


async def _price(gateway: BillingGateway) -> PlanPrice | None:
    """One seat's price, or None when the provider cannot be asked just now."""
    try:
        return await gateway.plan_price()
    except BillingError:
        return None


# --- Public ---------------------------------------------------------------------------


@router.get("/pricing", response_class=HTMLResponse)
async def pricing(request: Request) -> HTMLResponse:
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "public/pricing.html",
        {
            "free_limit": settings.free_plan_max_employees,
            "price_display": settings.price_display,
            "min_seats": plans.min_seats(),
        },
    )


# --- The billing page -----------------------------------------------------------------


@router.get(BILLING_PATH, response_class=HTMLResponse)
async def billing_page(
    request: Request,
    checked: str = "",
    organization: Organization = Depends(require_set_up_org),
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> HTMLResponse:
    settings = get_settings()
    view = await billing_service.overview(session, organization.id)
    price = await _price(gateway)
    context = {
        "user": user,
        "organization": organization,
        "view": view,
        "is_paid": organization.plan == Plan.PAID,
        "coverage": await plans.coverage(session, organization),
        "suggested_seats": max(
            await plans.suggested_seats(session, organization.id),
            # Never suggest fewer than the seats they have, or will have.
            (view.upcoming or view.current).quantity if view.current else 0,
        ),
        "min_seats": plans.min_seats(),
        "max_seats": plans.MAX_SEATS,
        "free_limit": settings.free_plan_max_employees,
        "seat_price": money(price.amount, price.currency) if price else None,
        "price_display": settings.price_display,
        "fake_billing": settings.billing_mode == "fake",
        # Not giving a plan, but not ended at Razorpay: offered for closing.
        "open_subscription": await billing_service.open_but_not_live(session, organization.id),
        # Razorpay may still hold an earlier subscription we could not cancel yet.
        "unsettled": await billing_service.unsettled(session, organization.id),
        # Set after "check with the payment provider", so the page can say it was done.
        "checked": bool(checked) and view.latest is not None,
        "state": None,
    }
    return templates.TemplateResponse(request, "app/billing.html", context)


@router.post("/app/billing/quote", response_class=HTMLResponse)
async def quote(
    request: Request,
    seats: str = Form(""),
    organization: Organization = Depends(require_set_up_org),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> HTMLResponse:
    """What this many seats would cost. Nothing is created or charged."""
    try:
        priced = await billing_service.quote(session, gateway, organization, _seats(seats))
    except SeatsRefused as refused:
        return _action(request, "error", message=str(refused))
    except BillingError:
        return _action(request, "error", message=_UNREACHABLE)
    return _action(request, "quote", **_quote_context(priced))


@router.post("/app/billing/subscribe", response_class=HTMLResponse)
async def subscribe(
    request: Request,
    seats: str = Form(""),
    organization: Organization = Depends(require_set_up_org),
    user: User = Depends(require_member),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> Response:
    """Create the subscription at Razorpay and open its payment window."""
    try:
        subscription, priced = await billing_service.start_checkout(
            session, gateway, organization, _seats(seats)
        )
    except SeatsRefused as refused:
        return _action(request, "error", message=str(refused))
    except BillingRefused as error:
        return _action(request, "error", message=f"The payment provider refused: {error}")
    except BillingError:
        return _action(request, "error", message=_UNREACHABLE)

    if get_settings().billing_mode == "fake":
        return _action(request, "fake_checkout", **_quote_context(priced))
    people = f"{priced.seats} {'employee' if priced.seats == 1 else 'employees'}"
    checkout = {
        "key": gateway.key_id,
        "subscription_id": subscription.razorpay_subscription_id,
        "name": "FooterPilot",
        "description": f"Paid plan for {people} at {organization.domain}",
        # A suggestion only: the admin can type another email and a phone number in
        # the payment window (the receipt goes to whatever they enter).
        "prefill": {"name": user.name, "email": user.email},
    }
    # billing.js opens Razorpay Checkout when it sees this event.
    return _action(
        request,
        "opening",
        headers={"HX-Trigger-After-Settle": json.dumps({"open-checkout": checkout})},
    )


@router.post("/app/billing/confirm", response_class=HTMLResponse)
async def confirm(
    request: Request,
    razorpay_payment_id: str = Form(max_length=64),
    razorpay_signature: str = Form(max_length=128),
    organization: Organization = Depends(require_set_up_org),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> Response:
    """Called by the payment window after a successful payment."""
    try:
        changed = await billing_service.confirm_payment(
            session, gateway, organization, razorpay_payment_id, razorpay_signature
        )
    except (NoSubscription, InvalidSignature):
        logger.warning("payment confirmation rejected org_id=%s", organization.id)
        return _action(
            request,
            "error",
            message="That payment could not be verified. If you were charged, your plan "
            "will still be updated once the payment provider confirms it.",
        )
    await follow_up(session, organization, changed)
    if await billing_service.awaiting_payment(session, organization.id) is None:
        return _go()
    return _action(request, "activating")


@router.get("/app/billing/activation", response_class=HTMLResponse)
async def activation(
    request: Request,
    organization: Organization = Depends(require_set_up_org),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> Response:
    """Polled after a payment until the provider confirms it.

    A webhook normally brings the news. For a short while after the payment the
    provider is also asked directly, so a late or missing webhook does not leave the
    page waiting.
    """
    waiting = await billing_service.awaiting_payment(session, organization.id)
    if waiting is None:
        return _go()
    if datetime.now(UTC) - waiting.created_at >= ACTIVATION_WINDOW:
        # Stop asking, and say so: the page must not go on promising "a few seconds".
        return _action(request, "delayed")
    try:
        changed = await billing_service.refresh(session, gateway, organization)
        await follow_up(session, organization, changed)
    except (NoSubscription, BillingError):
        pass  # keep waiting; the next poll or the webhook will settle it
    if await billing_service.awaiting_payment(session, organization.id) is None:
        return _go()
    return _action(request, "activating")


@router.post("/app/billing/refresh", response_class=HTMLResponse)
async def refresh(
    request: Request,
    organization: Organization = Depends(require_set_up_org),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> Response:
    """Ask the payment provider for the subscriptions' state now."""
    try:
        changed = await billing_service.refresh(session, gateway, organization)
        await follow_up(session, organization, changed)
    except NoSubscription:
        return _go()
    except BillingError:
        return _action(request, "error", message=_UNREACHABLE)
    # Reloads the page with the fresh details and a line saying the check was made.
    return _go(f"{BILLING_PATH}?checked=1")


@router.post("/app/billing/cancel", response_class=HTMLResponse)
async def cancel(
    request: Request,
    organization: Organization = Depends(require_set_up_org),
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> Response:
    try:
        changed = await billing_service.cancel(session, gateway, organization)
        await follow_up(session, organization, changed)
    except NoSubscription:
        pass
    except BillingRefused as error:
        return _action(request, "error", message=f"The payment provider refused: {error}")
    except BillingError:
        return _action(request, "error", message=_UNREACHABLE)
    return _go()


# --- Webhook --------------------------------------------------------------------------


@router.post(WEBHOOK_PATH, include_in_schema=False)
async def razorpay_webhook(
    request: Request,
    session: AsyncSession = Depends(get_session),
    gateway: BillingGateway = Depends(get_billing),
) -> JSONResponse:
    """Razorpay's notifications. Authenticated by signature, so it is exempt from CSRF.

    Any 2xx answer tells Razorpay the event arrived; anything else makes it retry,
    and it expects the answer within five seconds. So the event is only checked and
    stored here, and the worker applies it. If it cannot be handed to the worker
    the answer is an error, Razorpay sends the event again, and it is handed on then.
    """
    declared = request.headers.get("content-length", "")
    if declared.isdecimal() and int(declared) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413)
    body = await request.body()
    if len(body) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413)

    try:
        event_row_id = await billing_service.store_event(
            session,
            gateway,
            body,
            request.headers.get("x-razorpay-signature", ""),
            request.headers.get("x-razorpay-event-id"),
        )
    except InvalidSignature:
        logger.warning("webhook rejected: bad signature")
        raise HTTPException(status_code=400) from None
    except InvalidEvent:
        raise HTTPException(status_code=400) from None

    if event_row_id is None:
        return JSONResponse({"status": "duplicate"})
    await queue_event(event_row_id)
    return JSONResponse({"status": "queued"})


def status_text(status: str) -> str:
    """A subscription state in plain words, for the billing page."""
    return {
        SubscriptionStatus.CREATED: "Waiting for payment",
        SubscriptionStatus.AUTHENTICATED: "Payment method confirmed",
        SubscriptionStatus.ACTIVE: "Active",
        SubscriptionStatus.PENDING: "Payment failed, being retried",
        SubscriptionStatus.HALTED: "Stopped after failed payments",
        SubscriptionStatus.PAUSED: "Paused",
        SubscriptionStatus.CANCELLED: "Cancelled",
        SubscriptionStatus.COMPLETED: "Ended",
        SubscriptionStatus.EXPIRED: "Expired before payment",
    }.get(status, status.replace("_", " ").capitalize())


templates.env.filters["subscription_status"] = status_text
