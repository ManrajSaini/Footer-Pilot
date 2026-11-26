"""The paid plan: Razorpay subscriptions for a number of seats, and the events about them."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Integer, String, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class SubscriptionStatus(StrEnum):
    """Razorpay's subscription states. Which of them mean "paid" is decided in
    `app/services/plans.py`."""

    CREATED = "created"  # made by us, checkout not completed
    AUTHENTICATED = "authenticated"  # payment method authorised, first cycle not started
    ACTIVE = "active"
    PENDING = "pending"  # a charge failed and Razorpay is retrying
    HALTED = "halted"  # retries used up
    PAUSED = "paused"
    CANCELLED = "cancelled"
    COMPLETED = "completed"  # ran for its full length
    EXPIRED = "expired"  # never authorised in time


class Subscription(Base):
    """One subscription at Razorpay, as last reported by Razorpay.

    A subscription is for a fixed number of seats: Razorpay does not let the amount of
    a running subscription be changed for most payment methods. Changing the number
    of seats therefore creates a new subscription that starts when the running one's
    paid-up cycle ends. As soon as the new one is approved, the running one is
    cancelled at Razorpay, so it can never be charged again, and goes on counting
    here until the cycle already paid for ends (`paid_through`).
    """

    __tablename__ = "subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    razorpay_subscription_id: Mapped[str] = mapped_column(String(64), unique=True)
    razorpay_plan_id: Mapped[str] = mapped_column(String(64))
    # Stored as Razorpay sends it, with no check constraint: a state added by Razorpay
    # later must not make their webhook fail. Unknown states count as not paid.
    status: Mapped[str] = mapped_column(String(32), default=SubscriptionStatus.CREATED)
    quantity: Mapped[int] = mapped_column(Integer)  # seats billed each cycle
    # Seats this subscription covers until its current cycle ends, when that is more
    # than `quantity`: extra seats were paid for part-way through the cycle.
    covered_quantity: Mapped[int | None] = mapped_column(Integer)
    # For a subscription that follows another: when its billing starts.
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # One-time amount charged at approval (extra seats for the cycle in progress), in
    # the currency's smallest unit.
    upfront_amount: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    currency: Mapped[str | None] = mapped_column(String(8))
    current_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when we cancelled the subscription at Razorpay part-way through a cycle
    # that was already paid for: it still gives the paid plan until this moment.
    paid_through: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When Razorpay created the newest event applied to this row. Events can arrive
    # out of order; an older one must not undo a newer one.
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class BillingEvent(Base):
    """A webhook event from Razorpay. The unique event id makes a repeat delivery harmless.

    Not tied to an organisation, so the record survives if the organisation is deleted.
    Only the subscription part of the payload is kept: payment details (card, contact)
    are dropped before storing.
    """

    __tablename__ = "billing_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    razorpay_event_id: Mapped[str] = mapped_column(String(128), unique=True)
    event_type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
