"""Razorpay, through its Python SDK.

The SDK is synchronous, so every call runs in a thread. Its errors are turned into
BillingRefused (Razorpay said no) or BillingUnavailable (try again later).
"""

import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import Any

import razorpay
import requests
from razorpay.errors import BadRequestError, SignatureVerificationError

from app.billing.base import (
    BillingRefused,
    BillingUnavailable,
    PlanPrice,
    RemoteSubscription,
    parse_subscription,
)

# Razorpay needs a number of billing cycles. Its API reference allows up to 100 years
# and its integration guide says 10; ten years of monthly cycles is inside both. When
# they are used up the subscription "completes" and the organisation returns to free.
TOTAL_MONTHLY_CYCLES = 120
REQUEST_TIMEOUT = 20  # seconds


class RazorpayGateway:
    def __init__(self, key_id: str, key_secret: str, webhook_secret: str, plan_id: str) -> None:
        self._client = razorpay.Client(auth=(key_id, key_secret))
        self._key_id = key_id
        self._key_secret = key_secret
        self._webhook_secret = webhook_secret
        self._plan_id = plan_id
        self._price: PlanPrice | None = None

    @property
    def key_id(self) -> str:
        return self._key_id

    async def _call(self, function: Callable[..., Any], *args: Any) -> Any:
        try:
            return await asyncio.to_thread(function, *args, timeout=REQUEST_TIMEOUT)
        except BadRequestError as error:
            raise BillingRefused(str(error)) from error
        except (razorpay.errors.GatewayError, razorpay.errors.ServerError) as error:
            raise BillingUnavailable(str(error)) from error
        except requests.RequestException as error:
            raise BillingUnavailable("Razorpay could not be reached") from error

    @staticmethod
    def _parse(entity: Any) -> RemoteSubscription:
        try:
            return parse_subscription(entity)
        except (ValueError, AttributeError, TypeError) as error:
            raise BillingUnavailable("Razorpay sent an unexpected answer") from error

    async def plan_price(self) -> PlanPrice:
        # The price is fixed for a given plan id, so one successful read is kept.
        if self._price is None:
            plan = await self._call(self._client.plan.fetch, self._plan_id)
            try:
                amount, currency = plan["item"]["amount"], plan["item"]["currency"]
            except (KeyError, TypeError) as error:
                raise BillingUnavailable("Razorpay sent an unexpected answer") from error
            if not isinstance(amount, int) or amount <= 0 or not isinstance(currency, str):
                raise BillingUnavailable("Razorpay sent an unexpected answer")
            self._price = PlanPrice(amount, currency)
        return self._price

    async def create_subscription(
        self,
        *,
        quantity: int,
        notes: dict[str, str],
        start_at: datetime | None = None,
        upfront_amount: int = 0,
        upfront_label: str = "",
    ) -> RemoteSubscription:
        data: dict[str, Any] = {
            "plan_id": self._plan_id,
            "total_count": TOTAL_MONTHLY_CYCLES,
            "quantity": quantity,
            "customer_notify": True,  # Razorpay sends the payment emails and receipts
            "notes": notes,
        }
        if start_at is not None:
            data["start_at"] = int(start_at.timestamp())
        if upfront_amount > 0:
            # Razorpay calls this an add-on: a one-time amount charged at approval.
            price = await self.plan_price()
            data["addons"] = [
                {
                    "item": {
                        "name": upfront_label or "Upfront amount",
                        "amount": upfront_amount,
                        "currency": price.currency,
                    }
                }
            ]
        return self._parse(await self._call(self._client.subscription.create, data))

    async def fetch_subscription(self, subscription_id: str) -> RemoteSubscription:
        # The SDK's fetch takes a (here empty) query as its second argument.
        return self._parse(await self._call(self._client.subscription.fetch, subscription_id, {}))

    async def cancel_subscription(
        self, subscription_id: str, *, at_cycle_end: bool
    ) -> RemoteSubscription:
        data = {"cancel_at_cycle_end": at_cycle_end}
        return self._parse(
            await self._call(self._client.subscription.cancel, subscription_id, data)
        )

    def verify_payment(self, subscription_id: str, payment_id: str, signature: str) -> bool:
        try:
            return bool(
                self._client.utility.verify_subscription_payment_signature(
                    {
                        "razorpay_subscription_id": subscription_id,
                        "razorpay_payment_id": payment_id,
                        "razorpay_signature": signature,
                    }
                )
            )
        except SignatureVerificationError:
            return False

    def verify_webhook(self, body: bytes, signature: str) -> bool:
        try:
            # The SDK signs the text it is given; the raw bytes must decode unchanged.
            text = body.decode("utf-8")
            return bool(
                self._client.utility.verify_webhook_signature(text, signature, self._webhook_secret)
            )
        except (SignatureVerificationError, UnicodeDecodeError):
            return False
