"""What the application needs from the payment provider, and the errors it can raise.

`app/billing/real.py` talks to Razorpay; `app/billing/fake.py` needs no account.
Everything outside this package uses only what is defined here.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol


class BillingError(Exception):
    """Base class for payment provider failures."""


class BillingRefused(BillingError):
    """The provider understood the request and said no. The message is theirs."""


class BillingUnavailable(BillingError):
    """The provider could not be reached, or failed on its side. Worth trying again."""


@dataclass(frozen=True)
class RemoteSubscription:
    """A subscription as the provider describes it."""

    id: str
    plan_id: str
    status: str
    quantity: int
    current_start: datetime | None = None
    current_end: datetime | None = None


@dataclass(frozen=True)
class PlanPrice:
    """What one seat costs per billing cycle, in the currency's smallest unit."""

    amount: int
    currency: str


def money(amount: int, currency: str) -> str:
    """An amount in the smallest unit as text: 990000 INR becomes "₹9,900"."""
    value = amount / 100
    text = f"{value:,.0f}" if amount % 100 == 0 else f"{value:,.2f}"
    return f"₹{text}" if currency.upper() == "INR" else f"{currency.upper()} {text}"


def _moment(value: Any) -> datetime | None:
    """Razorpay sends times as Unix seconds, or null."""
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        return None
    return datetime.fromtimestamp(value, tz=UTC)


def parse_subscription(entity: dict[str, Any]) -> RemoteSubscription:
    """A Razorpay subscription entity (from the API or a webhook) as a RemoteSubscription.

    Raises ValueError if it is not a usable subscription entity.
    """
    subscription_id, status = entity.get("id"), entity.get("status")
    if not isinstance(subscription_id, str) or not isinstance(status, str):
        raise ValueError("not a subscription entity")
    quantity = entity.get("quantity")
    return RemoteSubscription(
        id=subscription_id,
        plan_id=str(entity.get("plan_id") or ""),
        status=status,
        quantity=quantity if isinstance(quantity, int) and quantity > 0 else 1,
        current_start=_moment(entity.get("current_start")),
        current_end=_moment(entity.get("current_end")),
    )


class BillingGateway(Protocol):
    @property
    def key_id(self) -> str:
        """The public key the payment window is opened with."""

    async def plan_price(self) -> PlanPrice:
        """The price of one seat for one billing cycle."""

    async def create_subscription(
        self,
        *,
        quantity: int,
        notes: dict[str, str],
        start_at: datetime | None = None,
        upfront_amount: int = 0,
        upfront_label: str = "",
        expire_by: datetime | None = None,
    ) -> RemoteSubscription:
        """Create a subscription for `quantity` seats, awaiting the customer's approval.

        With no `start_at` the first cycle is charged at approval. With one, billing
        starts then, and only `upfront_amount` (if any) is charged at approval.
        `expire_by` is the latest moment the customer can still approve it; without
        one, Razorpay keeps an unpaid subscription payable for 30 years.

        `notes["attempt"]` is how the subscription is found again if this call's
        answer never arrives (`find_subscription`).
        """

    async def find_subscription(self, attempt: str, since: datetime) -> RemoteSubscription | None:
        """The subscription that was created with `notes["attempt"] == attempt`, at
        or after `since`, or None if the provider holds no such subscription."""

    async def fetch_subscription(self, subscription_id: str) -> RemoteSubscription:
        """The subscription's current state at the provider."""

    async def cancel_subscription(
        self, subscription_id: str, *, at_cycle_end: bool
    ) -> RemoteSubscription:
        """Cancel now, or when the current billing cycle ends."""

    def verify_payment(self, subscription_id: str, payment_id: str, signature: str) -> bool:
        """Whether the payment window's success message really came from the provider."""

    def verify_webhook(self, body: bytes, signature: str) -> bool:
        """Whether a webhook request was signed with our webhook secret."""
