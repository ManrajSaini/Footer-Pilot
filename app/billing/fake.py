"""A stand-in for Razorpay that needs no account and moves no money.

Used when BILLING_MODE=fake (development and tests). It creates subscription ids,
accepts cancellations, and signs and checks messages with fixed
development secrets, so the real verification code paths run unchanged. What Razorpay
would report next (a payment, a failed charge, the end of a cycle) is played from the
billing page: see `app/web/dev_billing.py`.

It remembers subscriptions only in this process's memory. Another process (the worker)
asking about one gets BillingUnavailable, which callers already treat as "ask later".
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from app.billing.base import BillingUnavailable, PlanPrice, RemoteSubscription
from app.models import SubscriptionStatus

FAKE_KEY_ID = "rzp_fake_key"
FAKE_KEY_SECRET = "fake-key-secret"  # noqa: S105 - not a real credential
FAKE_WEBHOOK_SECRET = "fake-webhook-secret"  # noqa: S105 - not a real credential
FAKE_PLAN_ID = "plan_fake_monthly"
CYCLE = timedelta(days=30)
FAKE_PRICE = PlanPrice(9900, "INR")  # 99 rupees per seat per month


@dataclass(frozen=True)
class Created:
    """What a subscription was created with. Tests read these."""

    id: str
    quantity: int
    start_at: datetime | None
    upfront_amount: int
    upfront_label: str


def sign(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


class FakeBillingGateway:
    def __init__(self) -> None:
        self.subscriptions: dict[str, RemoteSubscription] = {}
        self.created: list[Created] = []
        # Every cancellation asked for: (subscription id, at the end of the cycle?).
        self.cancellations: list[tuple[str, bool]] = []
        self.price = FAKE_PRICE
        # Set to an exception to make the next calls fail the way Razorpay can.
        self.fail_with: Exception | None = None
        # Until when each subscription could be approved, as it was created.
        self.expiries: dict[str, datetime | None] = {}
        # The notes each subscription was created with.
        self.notes: dict[str, dict[str, str]] = {}
        # Set to make `create_subscription` create the subscription and then fail,
        # the way a lost answer looks from here: it exists, and we were not told.
        self.lose_answers = False

    @property
    def key_id(self) -> str:
        return FAKE_KEY_ID

    def _check(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    def _known(self, subscription_id: str) -> RemoteSubscription:
        try:
            return self.subscriptions[subscription_id]
        except KeyError:
            raise BillingUnavailable("the fake only knows subscriptions it made itself") from None

    def put(self, subscription: RemoteSubscription) -> None:
        """Record what "Razorpay" now says about a subscription (used by the simulator)."""
        self.subscriptions[subscription.id] = subscription

    async def plan_price(self) -> PlanPrice:
        self._check()
        return self.price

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
        self._check()
        subscription = RemoteSubscription(
            id=f"sub_fake{secrets.token_hex(6)}",
            plan_id=FAKE_PLAN_ID,
            status=SubscriptionStatus.CREATED,
            quantity=quantity,
        )
        self.put(subscription)
        self.created.append(
            Created(subscription.id, quantity, start_at, upfront_amount, upfront_label)
        )
        self.expiries[subscription.id] = expire_by
        self.notes[subscription.id] = dict(notes)
        if self.lose_answers:
            raise BillingUnavailable("the answer was lost on the way back")
        return subscription

    async def find_subscription(self, attempt: str, since: datetime) -> RemoteSubscription | None:
        self._check()
        for subscription_id, notes in self.notes.items():
            if notes.get("attempt") == attempt:
                return self.subscriptions[subscription_id]
        return None

    async def fetch_subscription(self, subscription_id: str) -> RemoteSubscription:
        self._check()
        return self._known(subscription_id)

    # Cancelling also works for a subscription this process has forgotten (the web
    # server was restarted): there is nothing real behind it to get wrong.

    async def cancel_subscription(
        self, subscription_id: str, *, at_cycle_end: bool
    ) -> RemoteSubscription:
        self._check()
        self.cancellations.append((subscription_id, at_cycle_end))
        subscription = self.subscriptions.get(subscription_id) or RemoteSubscription(
            id=subscription_id, plan_id=FAKE_PLAN_ID, status=SubscriptionStatus.ACTIVE, quantity=1
        )
        if not at_cycle_end:
            subscription = replace(subscription, status=SubscriptionStatus.CANCELLED)
        self.put(subscription)
        return subscription

    def verify_payment(self, subscription_id: str, payment_id: str, signature: str) -> bool:
        expected = sign(FAKE_KEY_SECRET, f"{payment_id}|{subscription_id}".encode())
        return hmac.compare_digest(expected, signature)

    def verify_webhook(self, body: bytes, signature: str) -> bool:
        return hmac.compare_digest(sign(FAKE_WEBHOOK_SECRET, body), signature)


def first_cycle(now: datetime | None = None) -> tuple[datetime, datetime]:
    start = (now or datetime.now(UTC)).replace(microsecond=0)
    return start, start + CYCLE
