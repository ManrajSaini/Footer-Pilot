"""The paid plan: Razorpay subscriptions for a number of seats, and the events about them."""

import uuid
from datetime import UTC, datetime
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
    paid-up cycle ends. Before the new one is created, the running one is cancelled
    at Razorpay, so it can never be charged again, and goes on counting here until
    the cycle already paid for ends (`paid_through`).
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


def _now() -> datetime:
    return datetime.now(UTC)


class CheckoutAttempt(Base):
    """A subscription this server is about to create at Razorpay, written down
    before Razorpay is asked.

    Asking Razorpay and saving its answer cannot be one step. If the answer is lost
    on the way back, or cannot be saved, Razorpay may hold a subscription we have
    no row for. This row is what remains in that case: its id travels with the
    request (the subscription's `notes.attempt`), so the subscription can be found
    at Razorpay afterwards.

    Three states, while `resolved_at` is empty:

    - Not sent (`sent_at` empty). Razorpay has not been asked. Whoever holds the
      organisation's billing lock may stop it (`stopped_at`): its checkout reads
      the row again, with that lock held, straight before it asks.
    - Sent (`sent_at` set). Razorpay was asked, or was about to be, and no answer
      is on record. The subscription may exist. It can be approved until
      `expire_by`, so until that has safely passed the attempt stays open and
      Razorpay goes on being asked about it, whatever it answered before.

    An attempt that was sent and has no subscription on record outlives its
    organisation (`org_id` is then empty): deleting an account must not throw away
    the one record a stray subscription can be found by. Such a row is deleted when
    its subscription has been cancelled, or a few days after it could last have
    been approved (`billing.settle_orphans`).
    """

    __tablename__ = "checkout_attempts"

    # Sent to Razorpay with the subscription, to find it by.
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="SET NULL"), index=True
    )
    # What the subscription was to be, should its row have to be written afterwards.
    seats: Mapped[int] = mapped_column(Integer)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    upfront_amount: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str | None] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # Saved (on a connection of its own) straight before Razorpay is asked, with
    # the latest moment the subscription can be approved, as Razorpay is told it.
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expire_by: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # It must not go ahead: the admin cancelled, or a newer checkout replaced it.
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What Razorpay holds for it is settled: the subscription below, which has a
    # row of its own; or nothing, because it was never sent, Razorpay refused, or
    # the time in which it could be approved is over.
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    razorpay_subscription_id: Mapped[str | None] = mapped_column(String(64))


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
