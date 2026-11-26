"""Subscriptions: buying seats, hearing from Razorpay, changing the seats, cancelling.

The organisation's plan and its number of paid seats are never set from anything the
browser sends. They change only when Razorpay tells us a subscription's state: in a
signed webhook, or in answer to a question this server asks Razorpay's API. `_apply`
is the single place where that state is copied in, and `_derive` the single place
where the plan and the seats are worked out from it.

Seats
    A subscription is for a fixed number of seats, because Razorpay does not let a
    running subscription's amount be changed for most payment methods. To change the
    seats the admin approves a new subscription that starts billing when the running
    one's paid-up cycle ends. If the new number is higher, the extra seats are charged
    for a full cycle at approval, so they are never free, and they are covered from
    then on.

Cancelling at Razorpay
    Whenever a subscription is replaced or the plan is cancelled, the subscription is
    cancelled at Razorpay immediately, never "at the end of the cycle": that way it
    cannot be charged again whatever happens. The time already paid for is kept on
    our side with `paid_through`.
"""

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.base import (
    BillingError,
    BillingGateway,
    BillingRefused,
    PlanPrice,
    RemoteSubscription,
    parse_subscription,
)
from app.models import BillingEvent, Organization, Plan, Subscription, SubscriptionStatus
from app.services import plans

logger = logging.getLogger(__name__)

# States after which Razorpay will never charge the subscription again.
ENDED = frozenset(
    {SubscriptionStatus.CANCELLED, SubscriptionStatus.COMPLETED, SubscriptionStatus.EXPIRED}
)
# A following subscription must start a little in the future for Razorpay to accept it.
MIN_TIME_TO_RENEWAL = timedelta(minutes=15)


class NoSubscription(Exception):
    """There is no subscription this action could apply to."""


class InvalidSignature(Exception):
    """A message that claims to be from Razorpay was not signed with our secret."""


class InvalidEvent(Exception):
    """A correctly signed webhook whose body is not an event."""


class SeatsRefused(Exception):
    """The requested number of seats cannot be bought right now. The message says why."""


# --- Reading --------------------------------------------------------------------------


async def list_subscriptions(session: AsyncSession, org_id: uuid.UUID) -> list[Subscription]:
    """Every subscription the organisation has had, newest first."""
    result = await session.execute(
        select(Subscription)
        .where(Subscription.org_id == org_id)
        .order_by(Subscription.created_at.desc(), Subscription.id)
    )
    return list(result.scalars())


def _is_live(subscription: Subscription) -> bool:
    """Razorpay holds it in a state that counts as paid (and may charge it again)."""
    return plans.plan_for_status(subscription.status) == Plan.PAID


def _counts(subscription: Subscription, now: datetime) -> bool:
    """Whether this subscription gives the organisation the paid plan right now.

    Either it is live at Razorpay, or we cancelled it there ourselves and the cycle
    that was already paid for has not ended yet.
    """
    if _is_live(subscription):
        return True
    return subscription.paid_through is not None and now < subscription.paid_through


@dataclass(frozen=True)
class Overview:
    """The organisation's subscriptions as the billing page needs them."""

    current: Subscription | None  # the one whose paid cycle is running now
    upcoming: Subscription | None  # approved; its billing starts when that cycle ends
    latest: Subscription | None  # the newest of any state (for "your payment failed")
    # The paid time is running out with nothing to follow it.
    cancelled_by_admin: bool = False


async def overview(
    session: AsyncSession, org_id: uuid.UUID, now: datetime | None = None
) -> Overview:
    now = now or datetime.now(UTC)
    rows = await list_subscriptions(session, org_id)
    latest = rows[0] if rows else None
    counting = [row for row in rows if _counts(row, now)]
    if not counting:
        return Overview(None, None, latest)
    live = [row for row in counting if _is_live(row)]
    # A following subscription waits, approved, until the paid cycle ends.
    waiting = next(
        (
            row
            for row in live
            if row.status == SubscriptionStatus.AUTHENTICATED and row.starts_at is not None
        ),
        None,
    )
    running = [row for row in counting if row is not waiting]
    if not running:
        # The cycle before it has ended and its own first charge is about to be made.
        return Overview(waiting, None, latest)
    return Overview(running[0], waiting, latest, cancelled_by_admin=not live)


# --- Working out the plan and the seats -----------------------------------------------


async def _derive(
    session: AsyncSession, organization: Organization, now: datetime | None = None
) -> bool:
    """Set the plan and the paid seats from the organisation's subscriptions.

    Returns True when either changed: the signatures then need another look.
    """
    now = now or datetime.now(UTC)
    rows = [row for row in await list_subscriptions(session, organization.id) if _counts(row, now)]
    plan = Plan.PAID if rows else Plan.FREE
    seats = max((row.covered_quantity or row.quantity) for row in rows) if rows else None
    changed = (organization.plan, organization.paid_seats) != (plan, seats)
    organization.plan, organization.paid_seats = plan, seats
    if changed:
        logger.info("plan now org_id=%s plan=%s seats=%s", organization.id, plan, seats)
    return changed


async def settle(session: AsyncSession, organization: Organization) -> bool:
    """Work out the plan and seats again and save them: paid-for time may have run out.

    Returns True when either changed.
    """
    changed = await _derive(session, organization)
    await session.commit()
    return changed


async def _retire_others(
    session: AsyncSession,
    gateway: BillingGateway,
    organization: Organization,
    keep: Subscription,
) -> None:
    """Make `keep` the organisation's only subscription at Razorpay.

    Razorpay's own "cancel at the end of the cycle" leaves no trace that can be
    checked, so nothing is left to it: every other subscription is cancelled there at
    once, which makes a second charge impossible. What the customer has already paid
    for is honoured here instead. A subscription with a paid cycle in progress goes
    on counting until that cycle ends (`paid_through`), and covers at least as many
    seats as the new one, because extra seats were paid for at approval.

    Once `keep` has started billing, the cycles before it are over and stop counting.
    A failed call is logged and tried again by the daily check.
    """
    taken_over = keep.starts_at is not None and keep.status == SubscriptionStatus.ACTIVE
    for row in await list_subscriptions(session, organization.id):
        if row.id == keep.id or row.status == SubscriptionStatus.CREATED:
            continue
        if row.status in ENDED:
            if row.paid_through is not None and taken_over:
                row.paid_through = None
                row.covered_quantity = None
            elif row.paid_through is not None:
                # A further change in the same paid cycle.
                row.covered_quantity = max(row.covered_quantity or row.quantity, keep.quantity)
            continue

        in_paid_cycle = row.status == SubscriptionStatus.ACTIVE and not taken_over
        if in_paid_cycle:
            row.covered_quantity = max(row.covered_quantity or row.quantity, keep.quantity)
        try:
            remote = await gateway.cancel_subscription(
                row.razorpay_subscription_id, at_cycle_end=False
            )
        except BillingError:
            logger.warning("could not retire an older subscription", exc_info=True)
            continue
        if in_paid_cycle:
            row.paid_through = row.current_end
        row.status = remote.status


async def _apply(
    session: AsyncSession,
    gateway: BillingGateway,
    organization: Organization,
    subscription: Subscription,
    remote: RemoteSubscription,
    *,
    event_at: datetime | None = None,
) -> bool:
    """Copy what Razorpay says into our row, then work out the plan and the seats.

    Returns True when the plan or the seats changed. Does not commit.

    `event_at` is when Razorpay created the webhook event carrying this state. Events
    can be delivered out of order, so one older than the newest already applied is
    ignored. An answer fetched from the API has no `event_at` and is always current.
    """
    if event_at is not None:
        if subscription.last_event_at is not None and event_at < subscription.last_event_at:
            logger.info("billing event ignored: older than the last one applied")
            return False
        subscription.last_event_at = event_at

    if subscription.status in ENDED and remote.status not in ENDED:
        # Razorpay never restarts an ended subscription, so this is a stray or
        # mistimed message. An ended subscription stays ended.
        logger.info("billing state ignored: the subscription has already ended")
        return False

    was_waiting = subscription.status == SubscriptionStatus.CREATED
    # A following subscription whose billing has just begun.
    took_over = (
        subscription.starts_at is not None
        and subscription.status != SubscriptionStatus.ACTIVE
        and remote.status == SubscriptionStatus.ACTIVE
    )
    subscription.status = remote.status
    subscription.quantity = remote.quantity
    if remote.plan_id:
        subscription.razorpay_plan_id = remote.plan_id
    if remote.current_start is not None:
        subscription.current_start = remote.current_start
    if remote.current_end is not None:
        subscription.current_end = remote.current_end

    if (was_waiting and _is_live(subscription)) or took_over:
        # The customer has just approved this one, or it has just started billing:
        # it replaces whatever came before.
        await _retire_others(session, gateway, organization, keep=subscription)
    return await _derive(session, organization)


async def refresh(
    session: AsyncSession, gateway: BillingGateway, organization: Organization
) -> bool:
    """Ask Razorpay where every live subscription stands, and apply the answers.

    Also lets paid-for time run out. Returns True when the plan or the seats changed.
    Raises NoSubscription when the organisation never had one, or BillingError.
    """
    rows = await list_subscriptions(session, organization.id)
    if not rows:
        raise NoSubscription
    changed = False
    # Oldest first, so that a newer one retires an older one last.
    for row in reversed([row for row in rows if row.status not in ENDED]):
        remote = await gateway.fetch_subscription(row.razorpay_subscription_id)
        changed = await _apply(session, gateway, organization, row, remote) or changed

    # Repeat a retirement that failed earlier (Razorpay was unreachable at the time).
    live = [row for row in await list_subscriptions(session, organization.id) if _is_live(row)]
    if len(live) > 1:
        await _retire_others(session, gateway, organization, keep=live[0])
    changed = await _derive(session, organization) or changed
    await session.commit()
    return changed


# --- Buying and changing seats --------------------------------------------------------


@dataclass(frozen=True)
class Quote:
    """What buying this many seats costs, and when."""

    seats: int
    covered_now: int | None  # seats the paid plan covers today; None on the free plan
    extra: int  # seats added for the cycle in progress, charged in full at approval
    price: PlanPrice
    starts_at: datetime | None  # when the new number is billed from; None means now

    @property
    def is_change(self) -> bool:
        return self.starts_at is not None

    @property
    def due_today(self) -> int:
        return (self.extra if self.is_change else self.seats) * self.price.amount

    @property
    def per_cycle(self) -> int:
        return self.seats * self.price.amount


async def quote(
    session: AsyncSession,
    gateway: BillingGateway,
    organization: Organization,
    seats: int,
    now: datetime | None = None,
) -> Quote:
    """Price a purchase of `seats` seats. Raises SeatsRefused or BillingError."""
    if not 1 <= seats <= plans.MAX_SEATS:
        raise SeatsRefused(f"Choose a number between 1 and {plans.MAX_SEATS:,}.")
    price = await gateway.plan_price()
    now = now or datetime.now(UTC)
    view = await overview(session, organization.id, now)
    current = view.current
    if current is None:
        return Quote(seats, None, 0, price, None)

    if _is_live(current) and current.status != SubscriptionStatus.ACTIVE:
        if current.status == SubscriptionStatus.PENDING:
            raise SeatsRefused(
                "The last charge failed and is being retried. Sort out the payment first, "
                "then change the seats."
            )
        raise SeatsRefused("Your payment is still being set up. Try again in a minute.")
    following = view.upcoming.quantity if view.upcoming else current.quantity
    if seats == following and not view.cancelled_by_admin:
        raise SeatsRefused(f"You already have {seats} {'seat' if seats == 1 else 'seats'}.")
    if current.current_end is None or current.current_end - now < MIN_TIME_TO_RENEWAL:
        raise SeatsRefused("Your plan is about to renew. Change the seats after that.")

    covered = organization.paid_seats or current.quantity
    return Quote(seats, covered, max(0, seats - covered), price, current.current_end)


async def _cancel_quietly(gateway: BillingGateway, subscription_id: str) -> None:
    try:
        await gateway.cancel_subscription(subscription_id, at_cycle_end=False)
    except BillingError:
        logger.warning("could not cancel an unpaid subscription", exc_info=True)


async def start_checkout(
    session: AsyncSession, gateway: BillingGateway, organization: Organization, seats: int
) -> tuple[Subscription, Quote]:
    """Create the subscription for `seats` seats and return it for the payment window.

    The price is worked out here, never taken from the browser. Earlier attempts that
    were never paid are dropped. Raises SeatsRefused or BillingError.
    """
    priced = await quote(session, gateway, organization, seats)
    for row in await list_subscriptions(session, organization.id):
        if row.status == SubscriptionStatus.CREATED:
            await _cancel_quietly(gateway, row.razorpay_subscription_id)
            await session.delete(row)

    upfront = priced.due_today if priced.is_change else 0
    label = f"{priced.extra} extra {'seat' if priced.extra == 1 else 'seats'} until renewal"
    remote = await gateway.create_subscription(
        quantity=seats,
        notes={"org_id": str(organization.id), "domain": organization.domain},
        start_at=priced.starts_at,
        upfront_amount=upfront,
        upfront_label=label if upfront else "",
    )
    subscription = Subscription(
        org_id=organization.id,
        razorpay_subscription_id=remote.id,
        razorpay_plan_id=remote.plan_id,
        status=remote.status,
        quantity=remote.quantity,
        starts_at=priced.starts_at,
        upfront_amount=upfront,
        currency=priced.price.currency,
    )
    session.add(subscription)
    await session.commit()
    logger.info(
        "checkout started org_id=%s seats=%s change=%s", organization.id, seats, priced.is_change
    )
    return subscription, priced


async def awaiting_payment(session: AsyncSession, org_id: uuid.UUID) -> Subscription | None:
    """The subscription whose payment window is open (or was abandoned), if any."""
    rows = await list_subscriptions(session, org_id)
    return next((row for row in rows if row.status == SubscriptionStatus.CREATED), None)


async def confirm_payment(
    session: AsyncSession,
    gateway: BillingGateway,
    organization: Organization,
    payment_id: str,
    signature: str,
) -> bool:
    """Check the payment window's success message, then ask Razorpay where things stand.

    The subscription id is ours, never the one the browser sends. Returns True when
    the plan or the seats changed. Raises NoSubscription or InvalidSignature. If
    Razorpay cannot be asked right now the payment is still genuine; the webhook, or
    the next check, brings the news.
    """
    subscription = await awaiting_payment(session, organization.id)
    if subscription is None:
        raise NoSubscription
    if not gateway.verify_payment(subscription.razorpay_subscription_id, payment_id, signature):
        raise InvalidSignature
    try:
        return await refresh(session, gateway, organization)
    except BillingError:
        logger.warning("payment confirmed but Razorpay could not be asked", exc_info=True)
        return False


# --- Webhooks -------------------------------------------------------------------------


@dataclass(frozen=True)
class Received:
    outcome: str  # "applied", "duplicate" or "ignored"
    # Set when the event changed this organisation's plan or seats.
    plan_changed: Organization | None = None


def _event_moment(payload: dict[str, Any]) -> datetime | None:
    created = payload.get("created_at")
    if isinstance(created, int | float) and not isinstance(created, bool) and created > 0:
        return datetime.fromtimestamp(created, tz=UTC)
    return None


def _subscription_entity(payload: dict[str, Any]) -> dict[str, Any] | None:
    try:
        entity = payload["payload"]["subscription"]["entity"]
    except (KeyError, TypeError):
        return None
    return entity if isinstance(entity, dict) else None


def _stored_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """The event without payment details: the payer's card, email and phone are dropped."""
    entity = _subscription_entity(payload)
    return {
        "event": payload.get("event"),
        "created_at": payload.get("created_at"),
        "payload": {"subscription": {"entity": entity}} if entity else {},
    }


async def receive_event(
    session: AsyncSession,
    gateway: BillingGateway,
    body: bytes,
    signature: str,
    event_id: str | None,
) -> Received:
    """Handle one webhook request. Raises InvalidSignature or InvalidEvent.

    Razorpay delivers each event at least once, so the same one can arrive again:
    the unique event id makes the repeat a no-op. Everything happens in a single
    transaction, so a failure part-way leaves no trace and Razorpay's retry starts
    clean.
    """
    if not gateway.verify_webhook(body, signature):
        raise InvalidSignature
    try:
        payload = json.loads(body)
    except ValueError as error:
        raise InvalidEvent from error
    if not isinstance(payload, dict) or not isinstance(payload.get("event"), str):
        raise InvalidEvent
    event_type: str = payload["event"]
    # Razorpay sends the id in a header. Without one, the body itself identifies it.
    event_id = (event_id or f"body:{hashlib.sha256(body).hexdigest()}")[:128]

    inserted = await session.execute(
        insert(BillingEvent)
        .values(
            id=uuid.uuid4(),
            razorpay_event_id=event_id,
            event_type=event_type[:64],
            payload=_stored_payload(payload),
        )
        .on_conflict_do_nothing(index_elements=[BillingEvent.razorpay_event_id])
        .returning(BillingEvent.id)
    )
    if inserted.scalar_one_or_none() is None:
        await session.rollback()
        return Received("duplicate")

    outcome, changed_org = "ignored", None
    entity = _subscription_entity(payload) if event_type.startswith("subscription.") else None
    if entity is not None:
        try:
            remote = parse_subscription(entity)
        except ValueError:
            remote = None
        if remote is not None:
            # Locked, so two events for one subscription are applied one after the other.
            subscription = (
                await session.execute(
                    select(Subscription)
                    .where(Subscription.razorpay_subscription_id == remote.id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            # No row: an attempt we dropped, or a subscription that is not ours.
            if subscription is not None:
                organization = await session.get(Organization, subscription.org_id)
                changed = await _apply(
                    session,
                    gateway,
                    organization,
                    subscription,
                    remote,
                    event_at=_event_moment(payload),
                )
                outcome = "applied"
                changed_org = organization if changed else None

    await session.execute(
        BillingEvent.__table__.update()
        .where(BillingEvent.razorpay_event_id == event_id)
        .values(processed_at=datetime.now(UTC))
    )
    await session.commit()
    logger.info("billing event event=%s outcome=%s", event_type, outcome)
    return Received(outcome, changed_org)


# --- Cancelling -----------------------------------------------------------------------


async def cancel(
    session: AsyncSession, gateway: BillingGateway, organization: Organization
) -> bool:
    """Cancel the paid plan. Returns True when the plan or seats changed straight away.

    Every subscription is cancelled at Razorpay at once, so nothing more can be
    charged. A cycle that has already been paid for is honoured here: the
    organisation keeps the paid plan and its seats until that cycle ends
    (`paid_through`). A subscription with no paid cycle (a seat change waiting for the
    renewal, a first payment still going through, a charge that is failing) simply
    ends. Raises NoSubscription or BillingError.
    """
    live = [row for row in await list_subscriptions(session, organization.id) if _is_live(row)]
    if not live:
        raise NoSubscription
    for row in live:
        in_paid_cycle = row.status == SubscriptionStatus.ACTIVE
        remote = await gateway.cancel_subscription(row.razorpay_subscription_id, at_cycle_end=False)
        if in_paid_cycle:
            row.paid_through = row.current_end
        row.status = remote.status
    changed = await _derive(session, organization)
    await session.commit()
    logger.info("paid plan cancelled org_id=%s", organization.id)
    return changed


async def close_all(
    session: AsyncSession, gateway: BillingGateway, organization: Organization
) -> int:
    """Before an account is deleted: make sure Razorpay can never charge it again.

    Every subscription that has not ended is cancelled there at once, including one
    that was never paid (its payment window may still be open in a browser) and one
    that is halted or paused. Returns how many were cancelled. Raises BillingError if
    one could not be; those already cancelled stay cancelled, and the caller must
    not go on to delete the account.
    """
    cancelled = 0
    for row in await list_subscriptions(session, organization.id):
        if row.status in ENDED:
            continue
        try:
            remote = await gateway.cancel_subscription(
                row.razorpay_subscription_id, at_cycle_end=False
            )
        except BillingRefused:
            # Razorpay refuses to cancel what has already ended there. Ask, and only
            # accept that answer.
            remote = await gateway.fetch_subscription(row.razorpay_subscription_id)
            if remote.status not in ENDED:
                raise
        row.status = remote.status
        await session.commit()
        cancelled += 1
    if cancelled:
        logger.info("all subscriptions closed org_id=%s cancelled=%s", organization.id, cancelled)
    return cancelled


async def organisations_to_reconcile(session: AsyncSession) -> list[uuid.UUID]:
    """Organisations with a subscription Razorpay may still change or charge, or with
    paid-for time that is running out (or ran out in the last two days)."""
    recently = datetime.now(UTC) - timedelta(days=2)
    result = await session.execute(
        select(Subscription.org_id)
        .where(
            or_(
                Subscription.status.not_in([*ENDED, SubscriptionStatus.CREATED]),
                Subscription.paid_through > recently,
            )
        )
        .distinct()
    )
    return list(result.scalars())
