"""The payment provider. Import the interface from `app.billing.base`."""

from fastapi import Request

from app.billing.base import BillingGateway
from app.config import Settings


def build_billing(settings: Settings) -> BillingGateway:
    """Razorpay or the fake, according to BILLING_MODE."""
    if settings.billing_mode == "fake":
        from app.billing.fake import FakeBillingGateway

        return FakeBillingGateway()

    # Imported here so fake mode never loads the Razorpay SDK.
    from app.billing.real import RazorpayGateway

    return RazorpayGateway(
        key_id=settings.razorpay_key_id,
        key_secret=settings.razorpay_key_secret.get_secret_value(),
        webhook_secret=settings.razorpay_webhook_secret.get_secret_value(),
        plan_id=settings.razorpay_plan_id,
    )


def get_billing(request: Request) -> BillingGateway:
    """FastAPI dependency. Tests swap `app.state.billing` for their own."""
    return request.app.state.billing
