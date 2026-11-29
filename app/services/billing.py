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

One subscription at Razorpay
    Before a new subscription is created, every other one that has not ended is
    cancelled at Razorpay, and nothing is created until Razorpay has confirmed each
    (`start_checkout`). So Razorpay never holds two that could be charged, whatever
    fails afterwards. The price: a change of seats that is started and not paid for
    leaves the plan cancelled, running until the cycle already paid for ends, and
    the admin has to buy again to carry on. The admin is told before continuing.

Written down first
    Asking Razorpay for a subscription and saving its answer cannot be one step. So
    the intention is saved first (`CheckoutAttempt`), and its id goes to Razorpay
    with the request. If the answer is lost on the way back, or cannot be saved,
    the attempt stays open: nothing more is created for the organisation until
    Razorpay has been asked what it holds for that attempt, and whatever is found
    is given a row and cancelled (`_settle_attempts`). "Razorpay shows nothing" is
    not taken as proof: such an attempt stays open, and is asked about again and
    again, until the subscription could no longer be approved. The same row is how
    "Cancel" stops a checkout that has not asked Razorpay yet, and it outlives a
    deleted account for as long as it is open (`settle_orphans`).

Cancelling at Razorpay
    Whenever a subscription is replaced or the plan is cancelled, the subscription is
    cancelled at Razorpay immediately, never "at the end of the cycle": that way it
    cannot be charged again whatever happens. The time already paid for is kept on
    our side with `paid_through`.

One at a time
    Everything that changes an organisation's subscriptions takes a lock on that
    organisation first (`_lock`), so a double click, a webhook and the daily check
    cannot interleave.

Nothing is forgotten
    A subscription's row is never deleted, and it is only marked as ended once
    Razorpay has said so. Should Razorpay ever hold more than one subscription that
    could be charged all the same (a state this code no longer creates, but one a
    stray event could describe), `unsettled` reports it, the worker keeps trying to
    cancel the older one, and the Billing page says so.
"""

import hashlib
import json
import logging
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, cast, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.base import (
    BillingError,
    BillingGateway,
    BillingRefused,
    BillingUnavailable,
    PlanPrice,
    RemoteSubscription,
    parse_subscription,
)
from app.db import side_session
from app.models import (
    BillingEvent,
    CheckoutAttempt,
    Organization,
    Plan,
    Subscription,
    SubscriptionStatus,
)
from app.services import plans

logger = logging.getLogger(__name__)

# States after which Razorpay will never charge the subscription again.
ENDED = frozenset(
    {SubscriptionStatus.CANCELLED, SubscriptionStatus.COMPLETED, SubscriptionStatus.EXPIRED}
)
# A following subscription must start a little in the future for Razorpay to accept it.
MIN_TIME_TO_RENEWAL = timedelta(minutes=15)
# How long the customer has to approve a subscription in the payment window. Razorpay
# is told this (`expire_by`); after it, an unpaid subscription expires there and can
# no longer be paid. Without it Razorpay would keep it payable for 30 years.
PAYMENT_WINDOW = timedelta(hours=1)
# A following subscription must be approved before its billing starts.
EXPIRY_MARGIN = timedelta(minutes=5)
# With a cancellation still not confirmed this close to a renewal, two subscriptions
# are about to be charged: reported as an error so someone can step in.
RENEWAL_ALARM = timedelta(hours=48)

# For this long after a request for a subscription went out without an answer, no
# other is created: our own request gives up after 20 seconds, and Razorpay may
# still be carrying it out. This is guidance for trying again, not proof that
# nothing was created: the attempt stays open after it (see `_settle_attempts`).
RETRY_AFTER = timedelta(seconds=60)
# How long after the last moment a subscription could be approved (`expire_by`) an
# attempt that Razorpay shows nothing for is finally closed.
WINDOW_MARGIN = timedelta(minutes=10)
# How long a closed attempt of a deleted account is kept, in case an event about
# its subscription still arrives. Razorpay goes on retrying a webhook for a day.
DETACHED_KEEP = timedelta(days=3)

ATTEMPT_IN_DOUBT = (
    "An earlier attempt to start a payment did not finish, and we are checking with "
    "the payment provider what became of it. Nothing has been charged. Try again in "
    "a minute."
)
CHECKOUT_STOPPED = "This payment was cancelled before it started. Nothing was created."

# Seats added part-way through what is paid for are charged by the day.
DAY = timedelta(days=1)
# The length of a cycle when Razorpay has not said when it began (the plan is monthly).
DEFAULT_CYCLE_DAYS = 30
# Razorpay takes no charge below one rupee (in the currency's smallest unit).
MIN_UPFRONT = 100


def _now() -> datetime:
    """The present moment. A function of its own so that tests of prices can set the day."""
    return datetime.now(UTC)


class NoSubscription(Exception):
    """There is no subscription this action could apply to."""


class InvalidSignature(Exception):
    """A message that claims to be from Razorpay was not signed with our secret."""


class InvalidEvent(Exception):
    """A correctly signed webhook whose body is not an event."""


class OrganizationGone(Exception):
    """The organisation was deleted while this request was waiting its turn."""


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


async def _lock(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Wait for, and hold until this transaction ends, the organisation's billing lock.

    An advisory lock, so it gets in the way of nothing else that reads or writes the
    organisation. Always taken before any subscription row is locked.

    Deleting an account holds this lock from cancelling its subscriptions until the
    organisation is gone. Whoever was waiting finds that out here, before creating
    anything at Razorpay for an account that no longer exists. Raises OrganizationGone.
    """
    key = int.from_bytes(org_id.bytes[:8], "big", signed=True)
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    exists = await session.execute(select(Organization.id).where(Organization.id == org_id))
    if exists.scalar_one_or_none() is None:
        raise OrganizationGone


async def unsettled(session: AsyncSession, org_id: uuid.UUID) -> bool:
    """Whether Razorpay may still hold a subscription that should have been cancelled.

    True when more than one subscription is live, or when an unpaid attempt is left
    over beside a live one (`_is_leftover`): its payment window could still be used.
    """
    rows = await list_subscriptions(session, org_id)
    live = [row for row in rows if _is_live(row)]
    return len(live) > 1 or any(_is_leftover(row, live[0]) for row in rows if live)


async def double_charge_near(
    session: AsyncSession, org_id: uuid.UUID, now: datetime | None = None
) -> bool:
    """Unsettled, and one of the subscriptions involved is due to be charged soon."""
    if not await unsettled(session, org_id):
        return False
    now = now or datetime.now(UTC)
    moments = [
        moment
        for row in await list_subscriptions(session, org_id)
        if _is_live(row)
        for moment in (row.current_end, row.starts_at)
        if moment is not None
    ]
    return any(moment - now < RENEWAL_ALARM for moment in moments)


def _is_leftover(row: Subscription, live: Subscription) -> bool:
    """An unpaid attempt that should no longer be payable now that `live` is.

    Either it is older than `live`, or it is another attempt at the same first
    purchase (it would start at once, not at a renewal). An unpaid attempt that is
    newer and starts at the renewal is a change of seats waiting for payment, which
    is as it should be.
    """
    return row.status == SubscriptionStatus.CREATED and (
        row.created_at < live.created_at or row.starts_at is None
    )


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

    An unpaid attempt left over beside `keep` is cancelled as well: its payment window
    may still be open somewhere. A failed call leaves the row as it was; `unsettled`
    then reports it, and the worker tries again (see `app/tasks/billing.py`).
    """
    taken_over = keep.starts_at is not None and keep.status == SubscriptionStatus.ACTIVE
    for row in await list_subscriptions(session, organization.id):
        if row.id == keep.id:
            continue
        if row.status == SubscriptionStatus.CREATED:
            if _is_leftover(row, keep):
                remote = await _cancel_quietly(gateway, row.razorpay_subscription_id)
                if remote is not None:
                    row.status = remote.status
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
            logger.warning(
                "could not retire an older subscription org_id=%s", organization.id, exc_info=True
            )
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
    asked_at: datetime | None = None,
) -> bool:
    """Copy what Razorpay says into our row, then work out the plan and the seats.

    Returns True when the plan or the seats changed. Does not commit.

    `subscription.last_event_at` is the moment our knowledge of the subscription is
    from. A webhook event carries the time Razorpay created it (`event_at`), and
    events can be delivered late and out of order, so one older than what we already
    know is ignored. An answer fetched from the API is as fresh as the moment it was
    asked for (`asked_at`), and moves that marker too: a late event from before the
    question must not undo the answer.
    """
    if event_at is not None:
        known = subscription.last_event_at
        # Compared in whole seconds, which is all an event's time has. An event from
        # the same second is not "older"; the caller settles that case by asking.
        if known is not None and int(event_at.timestamp()) < int(known.timestamp()):
            logger.info("billing event ignored: older than what is already known")
            return False
        subscription.last_event_at = event_at
    elif asked_at is not None and (
        subscription.last_event_at is None or asked_at > subscription.last_event_at
    ):
        subscription.last_event_at = asked_at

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
    await _lock(session, organization.id)
    rows = await list_subscriptions(session, organization.id)
    if not rows:
        raise NoSubscription
    changed = False
    # Oldest first, so that a newer one retires an older one last.
    for row in reversed([row for row in rows if row.status not in ENDED]):
        asked_at = datetime.now(UTC)
        remote = await gateway.fetch_subscription(row.razorpay_subscription_id)
        changed = (
            await _apply(session, gateway, organization, row, remote, asked_at=asked_at) or changed
        )

    # Repeat a retirement that failed earlier (Razorpay was unreachable at the time).
    if await unsettled(session, organization.id):
        live = [row for row in await list_subscriptions(session, organization.id) if _is_live(row)]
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
    extra: int  # seats added to what is paid for now, charged at approval by the day
    price: PlanPrice
    starts_at: datetime | None  # when the new number is billed from; None means now
    # Continuing cancels a subscription that is running now (or one already approved
    # for the next cycle). The page says so before the admin continues.
    replaces_running: bool = False
    # For a change: the days left of what is paid for (today counts as a whole day),
    # and the length of a billing cycle in days.
    days_left: int = 0
    cycle_days: int = 0

    @property
    def is_change(self) -> bool:
        return self.starts_at is not None

    @property
    def due_today(self) -> int:
        """A first purchase: the first cycle. A change: the extra seats for the days
        left, at a cycle's price divided by its days, to the nearest unit. More days
        than a cycle can be left (the next cycle is paid for already), and are charged."""
        if not self.is_change:
            return self.seats * self.price.amount
        if not self.extra:
            return 0
        whole = self.extra * self.price.amount * self.days_left
        return max((2 * whole + self.cycle_days) // (2 * self.cycle_days), MIN_UPFRONT)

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
    fewest = plans.min_seats()
    if seats < fewest and fewest > 1:
        raise SeatsRefused(f"The paid plan starts at {fewest} seats. Choose {fewest} or more.")
    if not fewest <= seats <= plans.MAX_SEATS:
        raise SeatsRefused(f"Choose a number between {fewest} and {plans.MAX_SEATS:,}.")
    price = await gateway.plan_price()
    now = now or _now()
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
    began, ends = current.current_start, current.current_end
    return Quote(
        seats,
        covered,
        max(0, seats - covered),
        price,
        ends,
        replaces_running=_is_live(current) or view.upcoming is not None,
        days_left=max(1, math.ceil((ends - now) / DAY)),
        cycle_days=(
            max(1, round((ends - began) / DAY))
            if began is not None and began < ends
            else DEFAULT_CYCLE_DAYS
        ),
    )


async def _cancel_confirmed(gateway: BillingGateway, subscription_id: str) -> RemoteSubscription:
    """Cancel a subscription at Razorpay and return it once Razorpay says it has ended.

    Razorpay refuses to cancel what has already ended there (cancelled before, or
    expired unpaid), so a refusal is followed by a question, and only "ended" is
    accepted as the answer. Raises BillingError in every other case: the subscription
    may then still be charged, or paid.
    """
    try:
        remote = await gateway.cancel_subscription(subscription_id, at_cycle_end=False)
    except BillingRefused:
        remote = await gateway.fetch_subscription(subscription_id)
        if remote.status not in ENDED:
            raise
    if remote.status not in ENDED:
        raise BillingUnavailable("Razorpay did not confirm the cancellation")
    return remote


async def _close_open(
    session: AsyncSession, gateway: BillingGateway, organization: Organization
) -> int:
    """Cancel at Razorpay every subscription of the organisation that has not ended,
    waiting for Razorpay to confirm each. Returns how many there were.

    That is the live ones, and also: an attempt still waiting for payment (its
    window may be open somewhere), and one that stopped after failed payments or
    was paused, which Razorpay would start again if a payment went through. A cycle
    that has already been paid for is honoured here: the organisation keeps the
    paid plan and its seats until that cycle ends (`paid_through`).

    Does not commit, except when Razorpay does not confirm one of them: then what
    was cancelled before it is saved, and BillingError is raised.
    """
    rows = [
        row for row in await list_subscriptions(session, organization.id) if row.status not in ENDED
    ]
    try:
        # Unpaid attempts first: nothing must stay payable.
        for row in sorted(rows, key=lambda row: row.status != SubscriptionStatus.CREATED):
            in_paid_cycle = row.status == SubscriptionStatus.ACTIVE
            remote = await _cancel_confirmed(gateway, row.razorpay_subscription_id)
            if in_paid_cycle:
                row.paid_through = row.current_end
            row.status = remote.status
    except BillingError:
        await _derive(session, organization)
        await session.commit()
        raise
    return len(rows)


async def _cancel_quietly(
    gateway: BillingGateway, subscription_id: str
) -> RemoteSubscription | None:
    """As `_cancel_confirmed`, for callers that carry on when it fails. Returns None
    when the subscription could not be cancelled (it may still be paid)."""
    try:
        return await _cancel_confirmed(gateway, subscription_id)
    except BillingError:
        logger.warning("an unpaid subscription could not be cancelled", exc_info=True)
        return None


async def _open_attempts(session: AsyncSession, org_id: uuid.UUID) -> list[CheckoutAttempt]:
    """Checkout attempts whose outcome at Razorpay is not on record, oldest first."""
    result = await session.execute(
        select(CheckoutAttempt)
        .where(CheckoutAttempt.org_id == org_id, CheckoutAttempt.resolved_at.is_(None))
        .order_by(CheckoutAttempt.created_at)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def _adopt(
    session: AsyncSession,
    attempt: CheckoutAttempt,
    remote: RemoteSubscription,
    *,
    status: str | None = None,
) -> Subscription:
    """Give a subscription that Razorpay holds for this attempt the row it never
    got, and note on the attempt which subscription it is. The attempt stays open:
    the caller closes it when the subscription is dealt with. Does not commit."""
    found = (
        await session.execute(
            select(Subscription).where(Subscription.razorpay_subscription_id == remote.id)
        )
    ).scalar_one_or_none()
    if found is None:
        found = Subscription(
            org_id=attempt.org_id,
            razorpay_subscription_id=remote.id,
            razorpay_plan_id=remote.plan_id,
            status=status or remote.status,
            quantity=remote.quantity,
            starts_at=attempt.starts_at,
            upfront_amount=attempt.upfront_amount,
            currency=attempt.currency,
            # The cycle it is in, if it has been paid for: cancelling it must keep
            # the time that was paid for (`paid_through` is taken from this).
            current_start=remote.current_start,
            current_end=remote.current_end,
        )
        session.add(found)
        await session.flush()
    attempt.razorpay_subscription_id = remote.id
    return found


async def _close_known(
    session: AsyncSession,
    gateway: BillingGateway,
    organization: Organization,
    attempt: CheckoutAttempt,
    *,
    strict: bool,
) -> bool:
    """Deal with the subscription an open attempt is known to have left at
    Razorpay, and close the attempt. Returns False, leaving the attempt open, when
    Razorpay did not confirm.

    The subscription is one whose checkout never recorded it, so nobody was shown
    its payment window: while it is still waiting for payment it is cancelled, and
    the attempt is closed only once Razorpay has confirmed that it ended. Until
    then the attempt stays open with the subscription's id on it, which keeps it in
    the worker's ten-minute round, where it is cancelled by that id.

    One that is in any other state is on record and is left to the rest of this
    module (a paid one is honoured; one that has ended needs nothing).
    """
    subscription = (
        await session.execute(
            select(Subscription).where(
                Subscription.razorpay_subscription_id == attempt.razorpay_subscription_id
            )
        )
    ).scalar_one_or_none()
    if subscription is None or subscription.status == SubscriptionStatus.CREATED:
        try:
            closed = await _cancel_confirmed(gateway, attempt.razorpay_subscription_id)
        except BillingError:
            if strict:
                raise
            logger.warning(
                "a subscription from an unrecorded checkout is not cancelled yet org_id=%s",
                organization.id,
                exc_info=True,
            )
            return False
        if subscription is not None:
            subscription.status = closed.status
    attempt.resolved_at = datetime.now(UTC)
    return True


async def _settle_attempts(
    session: AsyncSession,
    gateway: BillingGateway,
    organization: Organization,
    *,
    skip: uuid.UUID | None = None,
    stop: bool = False,
    strict: bool = True,
) -> tuple[int, bool]:
    """Go through the organisation's open checkout attempts. Returns (how many were
    changed, whether a new subscription must wait). The caller holds the billing
    lock, and commits.

    Whoever holds the lock knows that no checkout of this organisation is talking
    to Razorpay right now (a checkout holds the lock while it does).

    An attempt that was never sent (`sent_at` empty) created nothing. Its checkout
    is gone, or is waiting for the lock and will read the attempt again before it
    asks. With `stop` (the admin is cancelling, or starting another checkout) it is
    closed at once, which stops that checkout. Without (the worker), only once it
    is a minute old, so that a checkout in progress is not interrupted.

    An attempt that was sent may have left a subscription at Razorpay, so Razorpay
    is asked:

    - It holds the subscription. The subscription gets its row, and its id is
      noted on the attempt. Nobody was ever shown its payment window, so it is
      cancelled there as well, and the attempt is closed only when Razorpay has
      confirmed that (`_close_known`). An attempt that already carries the id is
      not looked up again: its subscription is cancelled by that id.
    - It holds nothing. That is not taken as final: nothing says a subscription
      shows up in Razorpay's list at once. The attempt stays open, and is asked
      about again by every later checkout and by the worker every ten minutes,
      until the time in which the subscription could be approved has safely
      passed (`_window_closed`). Only for the first minute after sending does it
      also hold up a new checkout: that is when a request that timed out here
      may still be carried out there.

    `strict` raises BillingError when Razorpay cannot be asked; otherwise that
    attempt stays open, and a new subscription must wait.
    """
    changed, wait = 0, False
    now = datetime.now(UTC)
    for attempt in await _open_attempts(session, organization.id):
        if attempt.id == skip:
            continue
        if attempt.razorpay_subscription_id is not None:
            # Found before, or named by an event, and not confirmed as closed yet.
            if await _close_known(session, gateway, organization, attempt, strict=strict):
                changed += 1
            else:
                wait = True
            continue
        if attempt.sent_at is None:
            if stop or now - attempt.created_at >= RETRY_AFTER:
                attempt.stopped_at = attempt.stopped_at or now
                attempt.resolved_at = now
                changed += 1
            continue
        try:
            remote = await gateway.find_subscription(str(attempt.id), attempt.created_at)
        except BillingError:
            if strict:
                raise
            logger.warning(
                "could not ask about a checkout attempt org_id=%s", organization.id, exc_info=True
            )
            wait = True
            continue
        if remote is not None:
            subscription = await _adopt(session, attempt, remote)
            changed += 1
            logger.warning(
                "subscription found for a checkout that never recorded it org_id=%s status=%s",
                organization.id,
                subscription.status,
            )
            if not await _close_known(session, gateway, organization, attempt, strict=strict):
                wait = True
        elif _window_closed(attempt, now):
            attempt.resolved_at = now
            changed += 1
        elif now - attempt.sent_at < RETRY_AFTER:
            wait = True
    return changed, wait


def _window_closed(attempt: CheckoutAttempt, now: datetime) -> bool:
    """Whether a subscription from this attempt can no longer be approved: the
    latest moment Razorpay was given for that (`expire_by`) is well behind us."""
    sent = attempt.sent_at or attempt.created_at
    return now >= (attempt.expire_by or sent + PAYMENT_WINDOW) + WINDOW_MARGIN


async def open_attempt_orgs(session: AsyncSession) -> list[uuid.UUID]:
    """Organisations with a checkout attempt that is still open."""
    result = await session.execute(
        select(CheckoutAttempt.org_id)
        .where(CheckoutAttempt.resolved_at.is_(None), CheckoutAttempt.org_id.is_not(None))
        .distinct()
    )
    return list(result.scalars())


async def settle_attempts(
    session: AsyncSession, gateway: BillingGateway, organization: Organization
) -> bool:
    """The worker's turn at `_settle_attempts`. Returns True when the plan or the
    seats changed. Raises OrganizationGone."""
    await _lock(session, organization.id)
    changed, _ = await _settle_attempts(session, gateway, organization, strict=False)
    plan_changed = await _derive(session, organization) if changed else False
    await session.commit()
    return plan_changed


async def settle_orphans(session: AsyncSession, gateway: BillingGateway) -> int:
    """Attempts that outlived their account. Returns how many are left on record.

    Deleting an account cancels every subscription Razorpay is known to hold for
    it. An attempt that was sent and never answered may have left one more, which
    Razorpay could not be asked about, or did not show, at that moment. The attempt
    is kept for exactly that (see `CheckoutAttempt`), and Razorpay is asked again
    here: a subscription that turns up is cancelled, whatever state it is in,
    because there is no account left for it.

    Once the subscription's id is known (it was found in Razorpay's list, or a
    signed event named it), it is written on the attempt and the list is not
    needed again: the subscription is cancelled by its id, and the row is deleted
    only when Razorpay has confirmed that it ended, however long that takes.

    A row with no id is never deleted on the strength of what was read at the start
    of this round: an event naming its subscription may be saved while Razorpay is
    being asked. When Razorpay shows nothing and the time in which the
    subscription could have been approved is over, the row is only marked as
    closed, by a statement that applies only while it still has no id. It then
    stays for `DETACHED_KEEP`, so that an event arriving late still finds it (and
    reopens it, see `_adopt_from_event`). After that it is deleted, again by a
    statement that applies only while it has no id, and only while no event that
    names it is stored and still waiting to be applied: the webhook has told
    Razorpay such an event arrived, so Razorpay will not send it again, and the
    worker may get to it late.
    """
    result = await session.execute(
        select(CheckoutAttempt)
        .where(CheckoutAttempt.org_id.is_(None))
        .order_by(CheckoutAttempt.created_at)
        .execution_options(populate_existing=True)
    )
    now = datetime.now(UTC)
    for attempt in list(result.scalars()):
        try:
            unknown = attempt.razorpay_subscription_id is None
            if unknown and attempt.resolved_at is None and attempt.sent_at is not None:
                remote = await gateway.find_subscription(str(attempt.id), attempt.created_at)
                if remote is not None:
                    attempt.razorpay_subscription_id = remote.id
                elif _window_closed(attempt, now):
                    await session.execute(
                        update(CheckoutAttempt)
                        .where(
                            CheckoutAttempt.id == attempt.id,
                            CheckoutAttempt.razorpay_subscription_id.is_(None),
                        )
                        .values(resolved_at=now)
                        .execution_options(synchronize_session=False)
                    )
            if attempt.razorpay_subscription_id is not None:
                await _cancel_confirmed(gateway, attempt.razorpay_subscription_id)
                logger.warning("subscription of a deleted account cancelled")
                await session.delete(attempt)
        except BillingError:
            logger.warning("could not settle a deleted account's attempt", exc_info=True)
    await session.flush()
    # An event that was accepted and not applied yet, whose subscription's notes
    # name the attempt (the same field `_adopt_from_event` goes by).
    named = BillingEvent.payload[("payload", "subscription", "entity", "notes", "attempt")]
    waiting_event = (
        select(BillingEvent.id)
        .where(
            BillingEvent.processed_at.is_(None),
            named.astext == cast(CheckoutAttempt.id, String),
        )
        .exists()
    )
    # Never sent: nothing can exist for it. Closed for long enough: nothing came.
    await session.execute(
        delete(CheckoutAttempt)
        .where(
            CheckoutAttempt.org_id.is_(None),
            CheckoutAttempt.razorpay_subscription_id.is_(None),
            or_(
                CheckoutAttempt.sent_at.is_(None),
                CheckoutAttempt.resolved_at < now - DETACHED_KEEP,
            ),
            ~waiting_event,
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    left = await session.execute(
        select(func.count()).select_from(CheckoutAttempt).where(CheckoutAttempt.org_id.is_(None))
    )
    return left.scalar_one()


async def _mark_sent(session: AsyncSession, attempt: CheckoutAttempt, **values: Any) -> None:
    """Save, straight before Razorpay is asked, that it is being asked.

    On a connection of its own: saving on the caller's would end its transaction
    and so give up the billing lock, and the request must go out with the lock
    held. That connection comes from a few set aside for this (`side_session`),
    not from the pool the caller's own came from, so a busy pool cannot hold it
    up. From here on the attempt counts as one that may have left a subscription
    at Razorpay, until an answer is on record.
    """
    async with side_session(session) as side:
        await side.execute(
            update(CheckoutAttempt)
            .where(CheckoutAttempt.id == attempt.id)
            .values(sent_at=datetime.now(UTC), **values)
        )
        await side.commit()
    await session.refresh(attempt)


async def _drop_attempt(
    session: AsyncSession, organization: Organization, attempt: CheckoutAttempt
) -> None:
    """Record that this attempt created nothing at Razorpay and never will: its
    checkout stopped before asking, or Razorpay refused. If even that cannot be
    saved, the attempt stays open and is settled by asking Razorpay later."""
    now = datetime.now(UTC)
    attempt.stopped_at = attempt.stopped_at or now
    attempt.resolved_at = attempt.resolved_at or now
    await _save_quietly(session, organization)


async def _save_quietly(session: AsyncSession, organization: Organization) -> None:
    """Save what a checkout that is about to fail has established so far (an
    attempt closed, a subscription found). The failure it is reporting matters
    more than this one, so an error here is only logged."""
    try:
        await _derive(session, organization)
        await session.commit()
    except Exception:
        logger.warning("could not save the state of a failed checkout", exc_info=True)
        await session.rollback()


async def start_checkout(
    session: AsyncSession, gateway: BillingGateway, organization: Organization, seats: int
) -> tuple[Subscription, Quote]:
    """Create the subscription for `seats` seats and return it for the payment window.

    The price is worked out here, never taken from the browser.

    The new subscription is only ever created when it will be the single one
    Razorpay holds for this organisation. First everything else that has not ended
    is cancelled there, with Razorpay's confirmation (`_close_open`): an earlier
    attempt that was never paid, one that stopped after failed payments or was
    paused, and, for a change of seats, the subscription that is running now (and
    one already approved for the next cycle). If Razorpay does not confirm, nothing
    new is created. So two subscriptions that could both be charged cannot exist,
    whatever fails after this point.

    For a change of seats this means the running subscription is cancelled before
    the new one is paid for. The cycle already paid for is kept on our side
    (`paid_through`), the new subscription's billing starts when it ends, and extra
    seats are covered once it is approved. If the admin does not complete the
    payment, the plan ends with that cycle unless they buy again; the quote says so
    (`Quote.replaces_running`).

    The new attempt can be approved for `PAYMENT_WINDOW`, after which it expires at
    Razorpay by itself.

    Razorpay is asked only for a subscription that is already written down
    (`CheckoutAttempt`), so that one whose answer is lost can be found again, and
    only while that attempt still stands: it is read again with the lock held
    straight before the request, and "Cancel" in between stops it. An earlier
    attempt whose outcome is unknown is settled first; while it cannot be, nothing
    is created.

    Raises SeatsRefused, OrganizationGone or BillingError.
    """
    await _lock(session, organization.id)
    # Priced first: a request that makes no sense is refused before anything is
    # cancelled.
    first = await quote(session, gateway, organization, seats)
    attempt = CheckoutAttempt(
        id=uuid.uuid4(),
        org_id=organization.id,
        seats=seats,
        starts_at=first.starts_at,
        upfront_amount=first.due_today if first.is_change else 0,
        currency=first.price.currency,
    )
    saved = False
    try:
        while True:
            # An earlier checkout that has not asked Razorpay yet is stopped: this
            # one takes its place.
            changed, wait = await _settle_attempts(
                session, gateway, organization, skip=attempt.id, stop=True
            )
            if wait:
                raise SeatsRefused(ATTEMPT_IN_DOUBT)
            closed = await _close_open(session, gateway, organization)
            if saved and not changed and not closed:
                break
            # Saved before anything new exists at Razorpay: this attempt, and that
            # the old subscription has ended and until when it was paid for. Saving
            # gives up the lock, so it is taken again, and the loop runs once more:
            # whatever another request did in between is dealt with the same way,
            # and this attempt is read again. It leaves the loop only when a whole
            # round, with the lock held throughout, found nothing left to do.
            if not saved:
                session.add(attempt)
            await _derive(session, organization)
            await session.commit()
            saved = True
            await _lock(session, organization.id)
            await session.refresh(attempt)
            if attempt.stopped_at is not None or attempt.resolved_at is not None:
                raise SeatsRefused(CHECKOUT_STOPPED)
        priced = await quote(session, gateway, organization, seats)
    except OrganizationGone:
        raise
    except Exception:
        if saved:
            # Razorpay was never asked for this one.
            await _drop_attempt(session, organization, attempt)
        else:
            # What was found out about earlier attempts on the way is kept.
            await _save_quietly(session, organization)
        raise

    upfront = priced.due_today if priced.is_change else 0
    label = (
        f"{priced.extra} extra {'seat' if priced.extra == 1 else 'seats'}, "
        f"{priced.days_left} {'day' if priced.days_left == 1 else 'days'} until renewal"
    )
    expire_by = datetime.now(UTC) + PAYMENT_WINDOW
    if priced.starts_at is not None:
        expire_by = min(expire_by, priced.starts_at - EXPIRY_MARGIN)
    try:
        await _mark_sent(
            session,
            attempt,
            expire_by=expire_by,
            starts_at=priced.starts_at,
            upfront_amount=upfront,
            currency=priced.price.currency,
        )
        remote = await gateway.create_subscription(
            quantity=seats,
            notes={
                "org_id": str(organization.id),
                "domain": organization.domain,
                "attempt": str(attempt.id),
            },
            start_at=priced.starts_at,
            upfront_amount=upfront,
            upfront_label=label if upfront else "",
            expire_by=expire_by,
        )
    except BillingRefused:
        # Razorpay understood the request and said no: nothing exists there.
        await _drop_attempt(session, organization, attempt)
        raise
    # Any other failure, here or in saving below, leaves the attempt open: Razorpay
    # may hold the subscription all the same. The next checkout, "Cancel" and the
    # daily check ask Razorpay about it (`_settle_attempts`).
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
    attempt.resolved_at = datetime.now(UTC)
    attempt.razorpay_subscription_id = remote.id
    await session.commit()
    logger.info(
        "checkout started org_id=%s seats=%s change=%s", organization.id, seats, priced.is_change
    )
    return subscription, priced


async def awaiting_payment(session: AsyncSession, org_id: uuid.UUID) -> Subscription | None:
    """The subscription whose payment window is open (or was abandoned), if any.

    An unpaid attempt left over beside a live subscription is not one: it could not
    be cancelled yet (see `unsettled`).
    """
    rows = await list_subscriptions(session, org_id)  # newest first
    live = next((row for row in rows if _is_live(row)), None)
    for row in rows:
        if row.status == SubscriptionStatus.CREATED and not (live and _is_leftover(row, live)):
            return row
    return None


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
    # Normally the attempt still waiting. But the webhook may have got here first,
    # in which case the subscription is already live: the payment is just as real.
    candidates = [
        row for row in await list_subscriptions(session, organization.id) if row.status not in ENDED
    ]
    if not candidates:
        raise NoSubscription
    if not any(
        gateway.verify_payment(row.razorpay_subscription_id, payment_id, signature)
        for row in candidates
    ):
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
    # The organisation the event was about, when it was one of ours.
    org_id: uuid.UUID | None = None


def _same_second(known: datetime | None, event_at: datetime | None) -> bool:
    return (
        known is not None
        and event_at is not None
        and int(known.timestamp()) == int(event_at.timestamp())
    )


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


async def store_event(
    session: AsyncSession,
    gateway: BillingGateway,
    body: bytes,
    signature: str,
    event_id: str | None,
) -> uuid.UUID | None:
    """Check a webhook request and store its event. Raises InvalidSignature or InvalidEvent.

    Returns the id of the stored event when it still has to be applied, or None when
    this event was applied before. Razorpay delivers each event at least once, and
    again whenever it gets no answer within a few seconds, so this does as little as
    possible: no call to Razorpay, no signature rewriting. Applying the event is the
    worker's job (`process_event`).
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

    await session.execute(
        insert(BillingEvent)
        .values(
            id=uuid.uuid4(),
            razorpay_event_id=event_id,
            event_type=event_type[:64],
            payload=_stored_payload(payload),
        )
        .on_conflict_do_nothing(index_elements=[BillingEvent.razorpay_event_id])
    )
    stored = (
        await session.execute(
            select(BillingEvent.id, BillingEvent.processed_at).where(
                BillingEvent.razorpay_event_id == event_id
            )
        )
    ).one()
    await session.commit()
    # A repeat of an event that was stored but not applied yet is handed on again:
    # that is how a job lost between storing and queueing gets a second chance.
    return None if stored.processed_at is not None else stored.id


async def process_event(
    session: AsyncSession, gateway: BillingGateway, event_row_id: uuid.UUID
) -> Received:
    """Apply a stored webhook event. Safe to run more than once for the same event.

    Everything happens in one transaction, with the organisation's billing lock
    held, so a failure part-way leaves the event unapplied and a retry starts clean.
    """
    event = (
        await session.execute(
            select(BillingEvent).where(BillingEvent.id == event_row_id).with_for_update()
        )
    ).scalar_one_or_none()
    if event is None or event.processed_at is not None:
        await session.rollback()
        return Received("duplicate")

    payload = event.payload
    outcome, changed_org, org_id = "ignored", None, None
    entity = _subscription_entity(payload) if event.event_type.startswith("subscription.") else None
    if entity is not None:
        try:
            remote = parse_subscription(entity)
        except ValueError:
            remote = None
        if remote is not None:
            org_id = (
                await session.execute(
                    select(Subscription.org_id).where(
                        Subscription.razorpay_subscription_id == remote.id
                    )
                )
            ).scalar_one_or_none()
            if org_id is None:
                org_id = await _adopt_from_event(session, entity, remote)
            if org_id is None:
                await _note_unknown_subscription(session, entity, remote, event.event_type)
            else:
                await _lock(session, org_id)
                # Locked, so two events for one subscription are applied in turn.
                subscription = (
                    await session.execute(
                        select(Subscription)
                        .where(Subscription.razorpay_subscription_id == remote.id)
                        .with_for_update()
                    )
                ).scalar_one()
                organization = await session.get(Organization, org_id)
                event_at = _event_moment(payload)
                if _same_second(subscription.last_event_at, event_at):
                    # Razorpay's event times are whole seconds. This event and what we
                    # already know fall in the same second, so there is no telling
                    # which is newer. Neither is trusted: Razorpay is asked. (If it
                    # cannot be, this fails and the job is tried again.)
                    asked_at = datetime.now(UTC)
                    remote = await gateway.fetch_subscription(remote.id)
                    changed = await _apply(
                        session, gateway, organization, subscription, remote, asked_at=asked_at
                    )
                else:
                    changed = await _apply(
                        session, gateway, organization, subscription, remote, event_at=event_at
                    )
                outcome = "applied"
                changed_org = organization if changed else None

    event.processed_at = datetime.now(UTC)
    await session.commit()
    logger.info("billing event event=%s outcome=%s", event.event_type, outcome)
    return Received(outcome, changed_org, org_id)


async def _adopt_from_event(
    session: AsyncSession, entity: dict[str, Any], remote: RemoteSubscription
) -> uuid.UUID | None:
    """An event about a subscription we have no row for, which one of our own
    checkouts created: its notes carry the id of a `CheckoutAttempt`. The answer to
    that checkout was lost or could not be saved. The subscription gets its row
    here, as one still waiting, and the event is then applied like any other.

    Returns the organisation's id, or None when the subscription is not from one
    of our attempts. Raises OrganizationGone.
    """
    notes = entity.get("notes")
    named = notes.get("attempt") if isinstance(notes, dict) else None
    try:
        attempt = await session.get(CheckoutAttempt, uuid.UUID(str(named)))
    except ValueError:
        return None
    if attempt is None:
        return None
    if attempt.org_id is None:
        # The account was deleted. This signed event says which subscription the
        # attempt left behind: that is kept, and reopens the attempt, so that
        # `settle_orphans` cancels the subscription by its id and keeps the row
        # until Razorpay confirms it has ended.
        attempt.razorpay_subscription_id = remote.id
        attempt.resolved_at = None
        if plans.plan_for_status(remote.status) == Plan.PAID:
            logger.error("payment for a subscription of a deleted account")
        return None
    # The checkout may be saving its answer this very moment: wait for it.
    await _lock(session, attempt.org_id)
    await _adopt(session, attempt, remote, status=SubscriptionStatus.CREATED)
    # On record from here on, and the event is applied to it like any other.
    attempt.resolved_at = datetime.now(UTC)
    logger.warning(
        "billing event for a subscription whose checkout never recorded it org_id=%s",
        attempt.org_id,
    )
    return attempt.org_id


async def _note_unknown_subscription(
    session: AsyncSession, entity: dict[str, Any], remote: RemoteSubscription, event_type: str
) -> None:
    """An event for a subscription we have no row for.

    Usually it belongs to another system sharing the Razorpay account (a test
    database, for example). But if it names one of our organisations and is being
    paid, someone is paying for a plan they are not getting: that must be seen.
    """
    notes = entity.get("notes")
    claimed = notes.get("org_id") if isinstance(notes, dict) else None
    try:
        organization = await session.get(Organization, uuid.UUID(str(claimed)))
    except ValueError:
        organization = None
    if organization is not None and plans.plan_for_status(remote.status) == Plan.PAID:
        logger.error(
            "payment for a subscription that is not on record org_id=%s event=%s",
            organization.id,
            event_type,
        )
    else:
        logger.info("billing event for an unknown subscription event=%s", event_type)


async def receive_event(
    session: AsyncSession,
    gateway: BillingGateway,
    body: bytes,
    signature: str,
    event_id: str | None,
) -> Received:
    """Store and apply an event in one go. For callers that are not Razorpay and can
    wait (the development simulator). The webhook stores, then hands on to the worker."""
    stored = await store_event(session, gateway, body, signature, event_id)
    if stored is None:
        return Received("duplicate")
    return await process_event(session, gateway, stored)


async def unprocessed_event_ids(
    session: AsyncSession, older_than: timedelta = timedelta(minutes=10)
) -> list[uuid.UUID]:
    """Stored events that were never applied: the job that should have done it was lost."""
    result = await session.execute(
        select(BillingEvent.id)
        .where(
            BillingEvent.processed_at.is_(None),
            BillingEvent.received_at < datetime.now(UTC) - older_than,
        )
        .order_by(BillingEvent.received_at)
    )
    return list(result.scalars())


# --- Cancelling -----------------------------------------------------------------------


async def cancel(
    session: AsyncSession, gateway: BillingGateway, organization: Organization
) -> bool:
    """Close everything the organisation has at Razorpay. Returns True when the plan
    or the seats changed straight away.

    Every subscription that has not ended is cancelled there at once, so nothing more
    can be charged or paid. That is the live ones, and also: an attempt still waiting
    for payment (its window may be open somewhere), and one that stopped after failed
    payments or was paused, which Razorpay would start again if a payment went
    through. A cycle that has already been paid for is honoured here: the organisation
    keeps the paid plan and its seats until that cycle ends (`paid_through`).

    A checkout that is under way is stopped as well. One that has not asked
    Razorpay yet finds its attempt marked as stopped when it reads it again, and
    creates nothing. One that is asking right now holds the lock this waits for,
    so its subscription is on record, and closed, by the time this returns. An
    earlier attempt that was sent and never answered is asked about; if Razorpay
    cannot say, or shows nothing yet, it stays open and the worker goes on asking
    (whatever it left there was never shown to anyone, and can be approved for an
    hour at most).

    Raises NoSubscription when there is nothing to close, or BillingError. If
    Razorpay does not confirm one of the cancellations, what was cancelled before it
    is saved, and the error is raised: the plan is then not reported as cancelled.
    """
    await _lock(session, organization.id)
    stopped, _ = await _settle_attempts(session, gateway, organization, stop=True, strict=False)
    closed = await _close_open(session, gateway, organization)
    if not closed and not stopped:
        raise NoSubscription
    changed = await _derive(session, organization)
    await session.commit()
    logger.info("subscriptions closed by the admin org_id=%s count=%s", organization.id, closed)
    return changed


async def open_but_not_live(session: AsyncSession, org_id: uuid.UUID) -> Subscription | None:
    """A subscription that gives no plan but has not ended at Razorpay: an attempt
    waiting for payment, or one that is halted or paused. The Billing page offers to
    close it."""
    for row in await list_subscriptions(session, org_id):
        if row.status not in ENDED and not _is_live(row):
            return row
    return None


async def close_all(
    session: AsyncSession, gateway: BillingGateway, organization: Organization
) -> int:
    """Before an account is deleted: make sure Razorpay can never charge it again.

    Every subscription that has not ended is cancelled there at once, including one
    that was never paid (its payment window may still be open in a browser) and one
    that is halted or paused, and each must be confirmed as ended by Razorpay.
    Returns how many were cancelled.

    On success nothing is committed and the organisation's billing lock stays held:
    the caller deletes the organisation in the same transaction, so no checkout can
    slip in between the last cancellation and the deletion. If one cancellation is
    not confirmed, what was done so far is saved and BillingError is raised; the
    caller must not delete the account.
    """
    await _lock(session, organization.id)
    # A subscription from a checkout whose answer was lost gets its row, and is
    # then cancelled below like the others. (A checkout that has not asked Razorpay
    # yet finds the organisation gone when it takes the lock.) An attempt Razorpay
    # cannot be asked about now, or shows nothing for yet, stays open: it is not
    # deleted with the organisation, and the worker goes on asking about it
    # (`settle_orphans`).
    await _settle_attempts(session, gateway, organization, stop=True, strict=False)
    cancelled = 0
    try:
        for row in await list_subscriptions(session, organization.id):
            if row.status in ENDED:
                continue
            in_paid_cycle = row.status == SubscriptionStatus.ACTIVE
            remote = await _cancel_confirmed(gateway, row.razorpay_subscription_id)
            if in_paid_cycle:
                row.paid_through = row.current_end  # still theirs if the deletion fails
            row.status = remote.status
            cancelled += 1
    except BillingError:
        await _derive(session, organization)
        await session.commit()
        raise
    if cancelled:
        logger.info("all subscriptions closed org_id=%s cancelled=%s", organization.id, cancelled)
    return cancelled


async def organisations_to_reconcile(session: AsyncSession) -> list[uuid.UUID]:
    """Organisations with a subscription that has not ended at Razorpay, or with
    paid-for time that is running out (or ran out in the last two days).

    "Not ended" includes an attempt that was never seen to be paid. It is asked
    about every day until Razorpay says it has ended (it expires there after
    `PAYMENT_WINDOW`, or is cancelled), because until then it can still be paid:
    this is what finds a first payment that neither the webhook nor the browser
    reported.

    Also those with a checkout attempt whose outcome is not on record.
    """
    attempts = await open_attempt_orgs(session)
    result = await session.execute(
        select(Subscription.org_id)
        .where(
            or_(
                Subscription.status.not_in(ENDED),
                Subscription.paid_through > datetime.now(UTC) - timedelta(days=2),
            )
        )
        .distinct()
    )
    return list(dict.fromkeys([*result.scalars(), *attempts]))
