"""Plans and billing: the free limit, buying and changing seats, Razorpay's webhook, cancelling.

Razorpay is never contacted. The app runs with its fake gateway, and webhook requests
are built and signed here the way Razorpay signs them.
"""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta

import pytest
import razorpay
import requests
from fastapi import FastAPI
from httpx2 import AsyncClient
from sqlalchemy import select, update

from app.billing.base import (
    BillingRefused,
    BillingUnavailable,
    PlanPrice,
    RemoteSubscription,
    money,
    parse_subscription,
)
from app.billing.fake import (
    FAKE_KEY_SECRET,
    FAKE_WEBHOOK_SECRET,
    Created,
    FakeBillingGateway,
    sign,
)
from app.billing.real import TOTAL_MONTHLY_CYCLES, RazorpayGateway
from app.config import get_settings
from app.db import Database
from app.models import (
    ApplyStatus,
    BillingEvent,
    CheckoutAttempt,
    Deployment,
    DeploymentTrigger,
    Employee,
    Organization,
    Plan,
    Subscription,
)
from app.services import billing as billing_service
from app.services import offboarding, plans
from app.services.sync import sync_org
from app.tasks import billing as billing_tasks
from app.tasks.billing import reconcile_all
from app.tasks.sync import request_sync
from tests.fakes import ScriptedDirectory, ScriptedGmail, gateways, person
from tests.helpers import HTMX, form, run_queue, sign_in

APPLY = "/app/designer/apply"
WEBHOOK = "/webhooks/razorpay"
PEOPLE = ["admin", "bea", "cal", "dan", "eve", "fay", "gus"]  # in address order
T0 = 1_800_000_000  # a fixed moment for event times (Unix seconds), in the future
MONTH = 30 * 86400
RENEWAL = datetime.fromtimestamp(T0 + MONTH, tz=UTC)  # end of the first paid cycle
RENEWAL_TEXT = RENEWAL.strftime("%d %b %Y")
PLAN = "plan_fake_monthly"


@pytest.fixture
def limit(monkeypatch) -> int:
    """The free plan covers five people for this test."""
    monkeypatch.setattr(get_settings(), "free_plan_max_employees", 5)
    return 5


@pytest.fixture
def on_day(monkeypatch):
    """Sets the day prices are worked out on, counted from the start of the first
    paid cycle (thirty days long): `on_day(20)` leaves ten days until the renewal.
    Without a call it is day 0, when a whole cycle is left."""

    def _set(day: float = 0) -> None:
        moment = datetime.fromtimestamp(T0 + day * 86400, tz=UTC)
        monkeypatch.setattr(billing_service, "_now", lambda: moment)

    _set()
    return _set


@pytest.fixture
def directory() -> ScriptedDirectory:
    return ScriptedDirectory([person(name, job_title="Engineer") for name in PEOPLE])


@pytest.fixture
def mail() -> ScriptedGmail:
    return ScriptedGmail()


@pytest.fixture
def billing(app: FastAPI) -> FakeBillingGateway:
    return app.state.billing


@pytest.fixture
async def owner(app: FastAPI, db: Database, make_owner, directory, mail):
    """A connected organisation of seven people, synced, with nothing designed yet."""
    app.state.google = gateways(directory, mail)
    user = await make_owner("admin@acme.test")
    assert (await sync_org(db, app.state.google, app.state.storage, user.org_id)).ok
    return user


@pytest.fixture
async def headers(client: AsyncClient, owner):
    """Signed in, with the Classic template chosen. HTMX request headers."""
    signed = sign_in(client, owner)
    await client.post("/app/designer/start", data={"template": "classic"}, headers=signed)
    return {**signed, **HTMX}


@pytest.fixture
async def live(client: AsyncClient, headers, run_jobs, mail):
    """The signature applied to everyone the plan covers."""
    response = await client.post(APPLY, data=form(), headers=headers)
    assert response.status_code == 200, response.text
    await run_jobs()
    return headers


async def read(client: AsyncClient, path: str) -> str:
    """A page's HTML with runs of whitespace collapsed, so wording can be matched."""
    response = await client.get(path)
    assert response.status_code == 200, response.status_code
    return squash(response.text)


def squash(text: str) -> str:
    """Whitespace collapsed, and dates as plain text (they are wrapped in <time> so the
    browser can show them in the viewer's time zone)."""
    return " ".join(re.sub(r"</?time[^>]*>", "", text).split())


async def organisation(db: Database, org_id) -> Organization:
    async with db.session() as session:
        return await session.get(Organization, org_id)


async def subscriptions(db: Database) -> list[Subscription]:
    """Every subscription row, oldest first."""
    async with db.session() as session:
        rows = await session.execute(select(Subscription).order_by(Subscription.created_at))
        return list(rows.scalars())


async def row_for(db: Database, sub_id: str) -> Subscription:
    return next(row for row in await subscriptions(db) if row.razorpay_subscription_id == sub_id)


async def statuses(db: Database) -> dict[str, str]:
    """Each person's signature status, by the part of their address before the @."""
    async with db.session() as session:
        rows = (await session.execute(select(Employee))).scalars()
        return {row.email.split("@")[0]: row.apply_status for row in rows}


async def over_limit(db: Database) -> list[str]:
    result = await statuses(db)
    return sorted(name for name, status in result.items() if status == ApplyStatus.OVER_LIMIT)


async def rows(db: Database, model, *order) -> list:
    async with db.session() as session:
        return list((await session.execute(select(model).order_by(*order))).scalars())


async def set_excluded(client: AsyncClient, db: Database, headers, name: str, excluded: bool):
    async with db.session() as session:
        person_id = (
            await session.execute(select(Employee.id).where(Employee.email == f"{name}@acme.test"))
        ).scalar_one()
    return await client.post(
        f"/app/employees/{person_id}/excluded",
        data={"excluded": "true" if excluded else "false"},
        headers=headers,
    )


async def sync(db: Database, run_jobs, org_id) -> None:
    async with db.session() as session:
        await request_sync(session, await session.get(Organization, org_id))
    await run_jobs()


def event_body(event: str, sub_id: str, status: str, *, at: int = T0, **entity) -> bytes:
    """A webhook body shaped like Razorpay's. By default a 7-seat first cycle."""
    return json.dumps(
        {
            "entity": "event",
            "account_id": "acc_test",
            "event": event,
            "contains": ["subscription", "payment"],
            "created_at": at,
            "payload": {
                "subscription": {
                    "entity": {
                        "id": sub_id,
                        "entity": "subscription",
                        "plan_id": PLAN,
                        "status": status,
                        "quantity": 7,
                        "current_start": T0,
                        "current_end": T0 + MONTH,
                        **entity,
                    }
                },
                "payment": {
                    "entity": {"id": "pay_1", "email": "payer@acme.test", "card": {"last4": "4366"}}
                },
            },
        }
    ).encode()


async def deliver(client: AsyncClient, body: bytes, *, event_id: str | None = "", signature=None):
    """Post a webhook the way Razorpay does: a signature, and no CSRF token."""
    request_headers = {
        "X-Razorpay-Signature": sign(FAKE_WEBHOOK_SECRET, body) if signature is None else signature,
        "Content-Type": "application/json",
    }
    if event_id is not None:
        request_headers["X-Razorpay-Event-Id"] = event_id or f"evt_{abs(hash(body))}"
    response = await client.post(WEBHOOK, content=body, headers=request_headers)
    # The webhook only stores the event; the worker applies it. Here that happens
    # straight away (mailbox jobs stay queued until the test runs them).
    await run_queue(client, "billing")
    return response


async def checkout(client: AsyncClient, db: Database, headers, seats: int = 7) -> str:
    """Start a purchase of `seats` seats; returns the Razorpay id awaiting payment."""
    response = await client.post("/app/billing/subscribe", data={"seats": seats}, headers=headers)
    assert response.status_code == 200 and "Simulated checkout" in response.text, response.text
    return (await subscriptions(db))[-1].razorpay_subscription_id


async def go_paid(client: AsyncClient, db: Database, headers, run_jobs, seats: int = 7) -> str:
    """Buy `seats` seats and deliver the events of a successful first payment."""
    sub_id = await checkout(client, db, headers, seats)
    for step, (event, status) in enumerate(
        [("authenticated", "authenticated"), ("activated", "active"), ("charged", "active")]
    ):
        body = event_body(f"subscription.{event}", sub_id, status, at=T0 + step, quantity=seats)
        assert (await deliver(client, body)).status_code == 200
    await run_jobs()
    return sub_id


async def change_seats(
    client: AsyncClient, db: Database, headers, run_jobs, seats: int, *, at: int = T0 + 1000
) -> str:
    """Approve a change to `seats` seats: authorised now, billed from the renewal."""
    sub_id = await checkout(client, db, headers, seats)
    body = event_body(
        "subscription.authenticated",
        sub_id,
        "authenticated",
        at=at,
        quantity=seats,
        current_start=None,
        current_end=None,
    )
    assert (await deliver(client, body)).json() == {"status": "queued"}
    await run_jobs()
    return sub_id


def open_at_razorpay(billing) -> list[str]:
    """The subscriptions "Razorpay" holds that have not ended: could be paid or charged."""
    return [
        sub_id
        for sub_id, remote in billing.subscriptions.items()
        if remote.status not in billing_service.ENDED
    ]


async def stray_attempt(db: Database, billing, org_id, seats: int) -> str:
    """A second subscription beside the running one, waiting for payment and due to
    start at the renewal. The app no longer creates this (it cancels the running one
    first); an earlier version did, and the code that copes with it is still there."""
    remote = await billing.create_subscription(
        quantity=seats, notes={"org_id": str(org_id)}, start_at=RENEWAL
    )
    async with db.session() as session:
        session.add(
            Subscription(
                org_id=org_id,
                razorpay_subscription_id=remote.id,
                razorpay_plan_id=remote.plan_id,
                status=remote.status,
                quantity=seats,
                starts_at=RENEWAL,
                upfront_amount=0,
                currency="INR",
            )
        )
        await session.commit()
    return remote.id


async def stray_second_subscription(
    client: AsyncClient, db: Database, billing, run_jobs, org_id, seats: int
) -> str:
    """As `stray_attempt`, and then approved: Razorpay reports it as authorised."""
    sub_id = await stray_attempt(db, billing, org_id, seats)
    body = event_body(
        "subscription.authenticated",
        sub_id,
        "authenticated",
        at=T0 + 1000,
        quantity=seats,
        current_start=None,
        current_end=None,
    )
    assert (await deliver(client, body)).json() == {"status": "queued"}
    await run_jobs()
    return sub_id


async def end_cycle(
    client: AsyncClient, db: Database, billing, run_jobs, new: str | None, seats: int = 0
) -> None:
    """The renewal. A following subscription is charged by Razorpay; with nothing to
    follow, the time that was paid for simply runs out and the daily check notices."""
    at = T0 + MONTH
    if new is not None:
        cycle = {"current_start": at, "current_end": at + MONTH, "quantity": seats}
        await deliver(client, event_body("subscription.charged", new, "active", at=at, **cycle))
    else:
        async with db.session() as session:
            await session.execute(
                update(Subscription)
                .where(Subscription.paid_through.is_not(None))
                .values(paid_through=datetime.now(UTC) - timedelta(minutes=1))
            )
            await session.commit()
        await reconcile_all(db, billing)
    await run_jobs()


# --- Plan rules -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "plan"),
    [
        ("created", Plan.FREE),
        ("authenticated", Plan.PAID),
        ("active", Plan.PAID),
        ("pending", Plan.PAID),
        ("halted", Plan.FREE),
        ("paused", Plan.FREE),
        ("cancelled", Plan.FREE),
        ("completed", Plan.FREE),
        ("expired", Plan.FREE),
        ("something_new", Plan.FREE),
        (None, Plan.FREE),
    ],
)
def test_each_subscription_status_maps_to_a_plan(status, plan):
    assert plans.plan_for_status(status) == plan


def test_seat_limit_follows_the_plan(limit):
    assert plans.seat_limit(Organization(plan=Plan.FREE)) == 5
    assert plans.seat_limit(Organization(plan=Plan.PAID, paid_seats=12)) == 12
    # A paid organisation with no seat count on record falls back to the free limit.
    assert plans.seat_limit(Organization(plan=Plan.PAID, paid_seats=None)) == 5


async def test_coverage_counts(db, owner, limit):
    async with db.session() as session:
        coverage = await plans.coverage(session, await session.get(Organization, owner.org_id))
        assert (coverage.limit, coverage.included, coverage.covered, coverage.over) == (5, 7, 5, 2)
        assert await plans.suggested_seats(session, owner.org_id) == 7


async def test_free_limit_blocks_deployment_to_the_extra_employees(
    client, db, owner, mail, limit, headers, run_jobs
):
    page = await read(client, "/app/designer")
    assert "Apply to 5 employees" in page  # the dialog counts only those covered
    assert "The free plan covers 5 employees" in page and "2 more are included" in page

    await client.post(APPLY, data=form(), headers=headers)
    await run_jobs()

    assert sorted(mail.written_to) == [f"{name}@acme.test" for name in PEOPLE[:5]]
    assert await statuses(db) == {
        **dict.fromkeys(PEOPLE[:5], ApplyStatus.APPLIED),
        "fay": ApplyStatus.OVER_LIMIT,
        "gus": ApplyStatus.OVER_LIMIT,
    }
    (deployment,) = await rows(db, Deployment)
    assert (deployment.total, deployment.succeeded) == (5, 5)

    employees = await read(client, "/app/employees")
    assert employees.count("Over plan limit") == 2
    assert "5 will get the signature" in employees and "2 over the plan" in employees
    dashboard = await read(client, "/app")
    assert "The free plan covers 5 employees" in dashboard and "5 of 5 places used" in dashboard


async def test_within_the_limit_nobody_is_marked(client, db, owner, mail, live):
    # The test default is a limit of 50.
    assert set((await statuses(db)).values()) == {ApplyStatus.APPLIED}
    assert "free plan covers" not in await read(client, "/app")


async def test_daily_reapply_leaves_the_extra_employees_alone(db, owner, mail, limit, live):
    from app.tasks.deploy import enforce_all

    mail.writes.clear()
    await enforce_all(db)
    latest = (await rows(db, Deployment, Deployment.created_at))[-1]
    assert (latest.trigger, latest.total) == (DeploymentTrigger.ENFORCE, 5)


async def test_excluding_someone_brings_the_next_person_within_the_limit(
    client, db, owner, mail, limit, live, run_jobs
):
    mail.writes.clear()
    response = await set_excluded(client, db, live, "bea", True)
    # At the limit one change can move someone else, so the whole table reloads.
    assert "employees-changed" in response.headers["HX-Trigger"]
    await run_jobs()

    assert mail.signature("bea@acme.test") == ""  # the company signature was removed
    assert "fay@acme.test" in mail.written_to and "gus@acme.test" not in mail.written_to
    assert await over_limit(db) == ["gus"]


async def test_including_someone_at_the_limit_leaves_them_over_it(
    client, db, owner, mail, limit, headers, run_jobs
):
    await set_excluded(client, db, headers, "cal", True)
    await client.post(APPLY, data=form(), headers=headers)
    await run_jobs()
    # Cal was out, so the five places went to admin, bea, dan, eve and fay.
    assert (await statuses(db))["fay"] == ApplyStatus.APPLIED
    mail.writes.clear()

    response = await set_excluded(client, db, headers, "cal", False)
    assert "Over plan limit" in response.text
    await run_jobs()
    assert mail.writes == []
    assert (await statuses(db))["cal"] == ApplyStatus.OVER_LIMIT


async def test_new_hire_over_the_limit_is_not_given_a_signature(
    db, owner, directory, mail, limit, live, run_jobs
):
    mail.writes.clear()
    directory.users.append(person("zed", job_title="Analyst"))
    await sync(db, run_jobs, owner.org_id)
    assert mail.writes == []
    assert (await statuses(db))["zed"] == ApplyStatus.OVER_LIMIT


async def test_someone_leaving_makes_room_for_the_next_person(
    db, owner, directory, mail, limit, live, run_jobs
):
    mail.writes.clear()
    directory.remove("g-dan")
    await sync(db, run_jobs, owner.org_id)
    assert mail.written_to == ["fay@acme.test"]
    assert await over_limit(db) == ["gus"]


async def test_people_who_already_have_the_signature_keep_their_place(db, owner, limit):
    """Cover goes first to mailboxes we already wrote, so it does not jump around."""
    async with db.session() as session:
        gus = (
            await session.execute(select(Employee).where(Employee.email == "gus@acme.test"))
        ).scalar_one()
        gus.applied_hash = "x" * 64
        await session.commit()
        await plans.refresh_coverage(session, await session.get(Organization, owner.org_id))
    assert await over_limit(db) == ["eve", "fay"]


async def test_apply_to_me_is_refused_when_my_mailbox_is_over_the_limit(
    client, db, owner, mail, monkeypatch, headers
):
    monkeypatch.setattr(get_settings(), "free_plan_max_employees", 1)
    async with db.session() as session:
        bea = (
            await session.execute(select(Employee).where(Employee.email == "bea@acme.test"))
        ).scalar_one()
        bea.applied_hash = "x" * 64  # Bea holds the only place
        await session.commit()

    response = await client.post("/app/designer/apply-test", data=form(), headers=headers)
    assert "over your plan" in response.text and 'href="/app/billing"' in response.text
    assert mail.writes == []


# --- Buying seats ---------------------------------------------------------------------


def test_money():
    assert money(9900, "INR") == "₹99"
    assert money(990000, "inr") == "₹9,900"
    assert money(9950, "INR") == "₹99.50"
    assert money(1500, "USD") == "USD 15"


async def test_billing_page_on_the_free_plan(client, owner, limit, headers):
    page = await read(client, "/app/billing")
    assert re.search(r">\s*Free\s*</p>", page)
    assert "5 of 5" in page and "2 more employees are included but not covered" in page
    # The price comes from the payment provider's plan; seats default to the headcount.
    assert "₹99 per seat per month" in page
    assert re.search(r'name="seats" value="7"', page) and 'hx-post="/app/billing/quote"' in page
    assert "test billing mode" in page
    assert "checkout.razorpay.com" not in page  # no payment script in fake mode


async def test_price_falls_back_to_the_configured_text(client, owner, billing, headers):
    billing.fail_with = BillingUnavailable("down")
    page = await read(client, "/app/billing")
    assert "$1 per user per month" in page and "₹99" not in page


async def test_quote_for_a_first_purchase(client, db, owner, headers):
    response = await client.post("/app/billing/quote", data={"seats": "7"}, headers=headers)
    text = squash(response.text)
    assert "7 seats at ₹99 each: ₹693 per month." in text
    assert "The first month, ₹693, is charged today" in text
    assert 'hx-post="/app/billing/subscribe"' in text and '"seats": "7"' in text
    # A quote creates nothing.
    assert await subscriptions(db) == []


async def test_buying_seats_creates_a_subscription_that_starts_now(
    client, db, owner, billing, headers
):
    response = await client.post("/app/billing/subscribe", data={"seats": "7"}, headers=headers)
    assert "Simulated checkout" in response.text and "₹693" in response.text

    (row,) = await subscriptions(db)
    assert (row.org_id, row.status, row.quantity) == (owner.org_id, "created", 7)
    assert (row.starts_at, row.upfront_amount, row.currency) == (None, 0, "INR")
    assert billing.created == [Created(row.razorpay_subscription_id, 7, None, 0, "")]
    # Nothing is paid yet, so nothing changed.
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.FREE, None)


async def test_an_earlier_unpaid_attempt_is_cancelled(client, db, owner, billing, headers):
    first = await checkout(client, db, headers, 7)
    second = await checkout(client, db, headers, 9)
    assert second != first
    # Cancelled at Razorpay, so its payment window can no longer be used. The row is
    # kept as the record of it.
    dropped, row = await subscriptions(db)
    assert (dropped.razorpay_subscription_id, dropped.status) == (first, "cancelled")
    assert (row.razorpay_subscription_id, row.quantity, row.status) == (second, 9, "created")
    assert billing.cancellations == [(first, False)]


@pytest.mark.parametrize(
    ("seats", "message"),
    [
        ("", "whole number"),
        ("abc", "whole number"),
        ("1.5", "whole number"),
        ("-3", "whole number"),
        ("٣", "whole number"),
        ("0", "The paid plan starts at 5 seats"),
        ("4", "The paid plan starts at 5 seats. Choose 5 or more."),
        ("100001", "between 5 and 100,000"),
        ("99999999999999999999", "between 5 and 100,000"),
    ],
)
async def test_seat_numbers_that_make_no_sense_are_refused(
    client, db, owner, headers, seats, message
):
    for path in ("/app/billing/quote", "/app/billing/subscribe"):
        response = await client.post(path, data={"seats": seats}, headers=headers)
        assert response.status_code == 200
        assert message in response.text and 'role="alert"' in response.text
    assert await subscriptions(db) == []


async def test_real_checkout_is_opened_with_our_subscription(
    client, db, owner, headers, monkeypatch
):
    monkeypatch.setattr(get_settings(), "billing_mode", "real")
    page = await read(client, "/app/billing")
    assert "https://checkout.razorpay.com/v1/checkout.js" in page and "js/billing.js" in page

    response = await client.post("/app/billing/subscribe", data={"seats": "6"}, headers=headers)
    options = json.loads(response.headers["HX-Trigger-After-Settle"])["open-checkout"]
    (row,) = await subscriptions(db)
    assert options["subscription_id"] == row.razorpay_subscription_id
    assert options["key"] == "rzp_fake_key"
    assert options["prefill"]["email"] == "admin@acme.test"
    assert "readonly" not in options  # the admin may enter another email and a phone
    assert "6 employees" in options["description"]
    # No amount is sent to the browser to pass on: Razorpay holds it with the subscription.
    assert "amount" not in options and "secret" not in json.dumps(options).lower()


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (BillingUnavailable("timeout"), "could not be reached"),
        (BillingRefused("The id provided does not exist"), "The id provided does not exist"),
    ],
)
async def test_buying_reports_a_provider_failure(
    client, db, owner, billing, headers, error, message
):
    billing.fail_with = error
    for path in ("/app/billing/quote", "/app/billing/subscribe"):
        response = await client.post(path, data={"seats": "7"}, headers=headers)
        assert 'role="alert"' in response.text
    assert message in response.text
    assert await subscriptions(db) == []


async def test_payment_confirmation_is_verified_and_then_checked_with_the_provider(
    client, db, owner, billing, headers
):
    sub_id = await checkout(client, db, headers)
    good = sign(FAKE_KEY_SECRET, f"pay_123|{sub_id}".encode())
    payment = {"razorpay_payment_id": "pay_123", "razorpay_signature": good}

    # Verified, but the provider still says "created": wait for it.
    waiting = await client.post("/app/billing/confirm", data=payment, headers=headers)
    assert "Payment received" in waiting.text and 'hx-get="/app/billing/activation"' in waiting.text
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    polled = await client.get("/app/billing/activation", headers=headers)
    assert "Payment received" in polled.text and "HX-Redirect" not in polled.headers

    # The provider now reports it active. The page's own polling picks that up, so a
    # webhook that is late (or cannot reach the server at all) does not matter.
    billing.put(RemoteSubscription(sub_id, PLAN, "active", 7))
    polled = await client.get("/app/billing/activation", headers=headers)
    assert polled.headers["HX-Redirect"] == "/app/billing"
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)


@pytest.mark.parametrize("forged", ["x", "0" * 64, "not-hex"])
async def test_a_forged_payment_confirmation_changes_nothing(
    client, db, owner, billing, headers, forged
):
    sub_id = await checkout(client, db, headers)
    billing.put(RemoteSubscription(sub_id, PLAN, "active", 7))
    response = await client.post(
        "/app/billing/confirm",
        data={"razorpay_payment_id": "pay_123", "razorpay_signature": forged},
        headers=headers,
    )
    assert "could not be verified" in response.text
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE


async def test_confirmation_signed_for_another_subscription_is_rejected(
    client, db, owner, billing, headers
):
    await checkout(client, db, headers)
    other = sign(FAKE_KEY_SECRET, b"pay_123|sub_someone_else")
    response = await client.post(
        "/app/billing/confirm",
        data={
            "razorpay_payment_id": "pay_123",
            "razorpay_signature": other,
            # Ignored: the server uses the subscription it created itself.
            "razorpay_subscription_id": "sub_someone_else",
        },
        headers=headers,
    )
    assert "could not be verified" in response.text


# --- Going paid and back --------------------------------------------------------------


async def test_upgrade_removes_the_powered_by_link_and_covers_the_seats_bought(
    client, db, owner, mail, limit, live, run_jobs
):
    assert "Powered by" in mail.signature("admin@acme.test")
    assert await over_limit(db) == ["fay", "gus"]
    mail.writes.clear()

    await go_paid(client, db, live, run_jobs, seats=7)

    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)
    assert sorted(mail.written_to) == sorted(f"{name}@acme.test" for name in PEOPLE)
    for name in PEOPLE:
        assert "Powered by" not in mail.signature(f"{name}@acme.test")
    assert set((await statuses(db)).values()) == {ApplyStatus.APPLIED}
    latest = (await rows(db, Deployment, Deployment.created_at))[-1]
    assert (latest.trigger, latest.total) == (DeploymentTrigger.PLAN_CHANGE, 7)
    # One plan change, one redeployment: the later events of the same payment add none.
    triggers = [row.trigger for row in await rows(db, Deployment)]
    assert triggers.count(DeploymentTrigger.PLAN_CHANGE) == 1

    (row,) = await subscriptions(db)
    assert (row.status, row.quantity, row.current_end) == ("active", 7, RENEWAL)

    page = await read(client, "/app/billing")
    assert re.search(r">\s*Paid\s*</p>", page) and "Next charge" in page and RENEWAL_TEXT in page
    assert "7 seats at ₹99 each" in page and "7 in use by included employees" in page
    assert "Cancel paid plan" in page
    assert "7 of 7 seats used" in await read(client, "/app")


async def test_paid_plan_covers_only_the_seats_bought(client, db, owner, mail, live, run_jobs):
    await go_paid(client, db, live, run_jobs, seats=5)

    assert (await organisation(db, owner.org_id)).paid_seats == 5
    assert await over_limit(db) == ["fay", "gus"]
    assert "Powered by" not in mail.signature("admin@acme.test")
    # The two without a seat keep what they had and are not written again.
    assert "Powered by" in mail.signature("gus@acme.test")

    billing_page = await read(client, "/app/billing")
    assert "2 more employees are included than you have seats for" in billing_page
    assert "You have 5 seats." in await read(client, "/app/designer")
    assert "Add seats" in await read(client, "/app")
    assert "5 of 5 seats used" in await read(client, "/app")
    assert "2 over the plan" in await read(client, "/app/employees")


async def test_a_hire_takes_a_free_seat_and_the_next_one_waits(
    client, db, owner, directory, mail, live, run_jobs
):
    await go_paid(client, db, live, run_jobs, seats=8)  # one seat spare
    mail.writes.clear()

    directory.users.append(person("zed"))
    await sync(db, run_jobs, owner.org_id)
    assert mail.written_to == ["zed@acme.test"]
    assert "Powered by" not in mail.signature("zed@acme.test")

    directory.users.append(person("yan"))
    await sync(db, run_jobs, owner.org_id)
    assert await over_limit(db) == ["yan"]
    assert "yan@acme.test" not in mail.written_to


async def test_downgrade_restores_the_link_and_the_free_limit(
    client, db, owner, mail, limit, live, run_jobs
):
    sub_id = await go_paid(client, db, live, run_jobs)
    mail.writes.clear()

    body = event_body("subscription.halted", sub_id, "halted", at=T0 + 100)
    assert (await deliver(client, body)).status_code == 200
    await run_jobs()

    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.FREE, None)
    # The five the free plan covers get the link back. The other two are left as they are.
    assert sorted(mail.written_to) == [f"{name}@acme.test" for name in PEOPLE[:5]]
    assert "Powered by" in mail.signature("admin@acme.test")
    assert await over_limit(db) == ["fay", "gus"]
    page = await read(client, "/app/billing")
    assert "payment failed several times" in page and "See the price" in page


# --- Changing the number of seats -----------------------------------------------------


async def test_adding_seats_charges_them_by_the_day_and_covers_them_at_once(
    client, db, owner, mail, billing, live, run_jobs, on_day
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    mail.writes.clear()
    on_day(20)

    response = await client.post("/app/billing/quote", data={"seats": "7"}, headers=live)
    text = squash(response.text)
    assert "From 5 to 7 seats." in text
    # Two extra seats for the ten days left of thirty: a third of a month's price.
    assert "Today: ₹66" in text and "for the 2 extra seats, for the 10 days left" in text
    assert "A seat costs ₹99 for a full month; you pay only for the days you get" in text
    assert f"From {RENEWAL_TEXT}: ₹693 per month" in text
    # Said before anything happens: continuing cancels the running subscription.
    assert "your current subscription is cancelled at the payment provider" in text
    assert "If you do not complete the payment, your plan ends on that date" in text
    assert billing.cancellations == []

    response = await client.post("/app/billing/subscribe", data={"seats": "7"}, headers=live)
    assert "Simulated checkout" in response.text and "₹66" in response.text
    _, new_row = await subscriptions(db)
    new = new_row.razorpay_subscription_id
    # The new subscription starts billing exactly when the running one's cycle ends.
    assert billing.created[-1] == Created(
        new, 7, RENEWAL, 6600, "2 extra seats, 10 days until renewal"
    )
    assert (new_row.status, new_row.starts_at, new_row.upfront_amount) == (
        "created",
        RENEWAL,
        6600,
    )
    # The running subscription was cancelled at Razorpay before the new one was
    # created, so the two never exist side by side. The month already paid for is
    # kept here, and until the payment goes through the seats are what they were.
    assert billing.cancellations == [(old, False)]
    assert open_at_razorpay(billing) == [new]
    old_row = await row_for(db, old)
    assert (old_row.status, old_row.paid_through) == ("cancelled", RENEWAL)
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 5)

    await change_seats(client, db, live, run_jobs, 7)  # drops that attempt and pays a new one
    old_row, dropped, new_row = await subscriptions(db)
    assert dropped.status == "cancelled"
    new = new_row.razorpay_subscription_id

    assert (await organisation(db, owner.org_id)).paid_seats == 7
    assert await over_limit(db) == []
    assert sorted(mail.written_to) == ["fay@acme.test", "gus@acme.test"]
    assert "Powered by" not in mail.signature("gus@acme.test")
    # The old subscription is cancelled at Razorpay at once, so it can never be charged
    # again. Here it goes on counting until the month already paid for ends. (The
    # unpaid first attempt above was dropped too.)
    assert (old, False) in billing.cancellations
    assert all(at_cycle_end is False for _, at_cycle_end in billing.cancellations)
    assert (old_row.status, old_row.paid_through, old_row.covered_quantity) == (
        "cancelled",
        RENEWAL,
        7,
    )
    assert (new_row.status, new_row.quantity) == ("authenticated", 7)

    page = await read(client, "/app/billing")
    assert "Your change is in place" in page and f"7 seats from {RENEWAL_TEXT}" in page
    assert "5 seats at ₹99 each" in page  # still the amount billed this month
    assert "2 more added since, paid for until the renewal" in page
    assert "Your paid plan is cancelled" not in page

    # The renewal: one subscription, seven seats, one charge a month from here on.
    await end_cycle(client, db, billing, run_jobs, new, 7)
    old_row, _, new_row = await subscriptions(db)
    assert (old_row.status, old_row.paid_through, new_row.status) == ("cancelled", None, "active")
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)
    page = await read(client, "/app/billing")
    assert "7 seats at ₹99 each" in page and "Your change is in place" not in page


async def test_a_hundred_extra_seats_are_never_free(
    client, db, owner, billing, live, run_jobs, on_day
):
    await go_paid(client, db, live, run_jobs, seats=7)
    response = await client.post("/app/billing/quote", data={"seats": "107"}, headers=live)
    text = squash(response.text)
    assert "Today: ₹9,900" in text and "for the 100 extra seats" in text
    assert f"From {RENEWAL_TEXT}: ₹10,593 per month" in text

    await checkout(client, db, live, 107)
    assert billing.created[-1].upfront_amount == 100 * 9900
    # Not paid: the hundred are not covered.
    assert (await organisation(db, owner.org_id)).paid_seats == 7


@pytest.mark.parametrize(
    ("day", "extra", "days_left", "amount"),
    [
        (0, 2, 30, 19800),  # a whole cycle is left: the full price
        (20, 2, 10, 6600),  # ten days of thirty
        (20.5, 1, 10, 3300),  # part of a day counts as a whole day
        (29.5, 1, 1, 330),  # the last day
        # The cycle paid for has not begun yet (the one before it is still running):
        # every day until it ends is charged, which is more than one cycle's price.
        (-15, 1, 45, 14850),
    ],
)
async def test_extra_seats_cost_a_cycles_price_by_the_day(
    client, db, owner, billing, live, run_jobs, day, extra, days_left, amount
):
    await go_paid(client, db, live, run_jobs, seats=5)
    now = datetime.fromtimestamp(T0 + day * 86400, tz=UTC)
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        priced = await billing_service.quote(session, billing, organization, 5 + extra, now)
    assert (priced.extra, priced.days_left, priced.cycle_days) == (extra, days_left, 30)
    assert priced.due_today == amount
    assert priced.per_cycle == (5 + extra) * 9900  # the monthly bill is not touched by it


def test_the_amount_for_extra_seats_is_rounded_and_has_a_minimum():
    def due(extra: int, days_left: int, cycle_days: int, seat: int = 9900) -> int:
        return billing_service.Quote(
            10,
            5,
            extra,
            PlanPrice(seat, "INR"),
            RENEWAL,
            days_left=days_left,
            cycle_days=cycle_days,
        ).due_today

    assert due(1, 7, 31) == 2235  # 2,235.48
    assert due(1, 17, 31) == 5429  # 5,429.03
    assert due(3, 1, 31) == 958  # 958.06
    assert due(1, 1, 8) == 1238  # 1,237.5: a half goes up
    assert due(1, 1, 365, seat=20000) == 100  # 54.79: the least Razorpay will charge
    assert due(0, 10, 30) == 0  # fewer seats: nothing today


async def test_the_paid_plan_starts_at_five_seats(client, db, owner, headers, billing):
    """The owner's rule: no paid plan below five seats. A smaller team may still buy
    it, and pays for five."""
    assert get_settings().paid_plan_min_seats == 5

    page = await read(client, "/app/billing")
    assert re.search(r'name="seats" value="7" min="5"', page)  # seven people are included
    assert "from 5 upwards" in page and "No setup fee and no platform fee" in page

    for path in ("/app/billing/quote", "/app/billing/subscribe"):
        response = await client.post(path, data={"seats": "4"}, headers=headers)
        assert "The paid plan starts at 5 seats" in response.text
    assert await subscriptions(db) == [] and billing.created == []

    five = await client.post("/app/billing/quote", data={"seats": "5"}, headers=headers)
    assert "5 seats at ₹99 each: ₹495 per month." in squash(five.text)


async def test_a_small_team_is_offered_the_minimum_not_its_headcount(
    client, db, owner, headers, directory, app
):
    # Three people left in the directory: the form still starts at five.
    del directory.users[3:]
    await sync_org(db, app.state.google, app.state.storage, owner.org_id)
    page = await read(client, "/app/billing")
    assert re.search(r'name="seats" value="5" min="5"', page)


async def test_fewer_than_the_minimum_cannot_be_chosen_later_either(
    client, db, owner, live, run_jobs
):
    await go_paid(client, db, live, run_jobs, seats=7)
    response = await client.post("/app/billing/quote", data={"seats": "4"}, headers=live)
    assert "The paid plan starts at 5 seats" in response.text
    down = await client.post("/app/billing/quote", data={"seats": "5"}, headers=live)
    assert "Nothing extra is charged today" in squash(down.text)


def test_the_minimum_is_a_setting(monkeypatch):
    monkeypatch.setattr(get_settings(), "paid_plan_min_seats", 10)
    assert plans.min_seats() == 10
    monkeypatch.setattr(get_settings(), "paid_plan_min_seats", 0)
    assert plans.min_seats() == 1  # never fewer than one seat


async def test_the_pricing_page_states_the_minimum_and_that_there_are_no_other_fees(client):
    page = squash((await client.get("/pricing")).text)
    assert "No setup fee. No platform fee. You pay per seat, from 5 seats." in page
    assert "pays for 5 and gets the signature without" in page
    assert "you pay for it only for the days left until your renewal" in page


async def test_every_paying_customer_can_change_seats(client, db, owner, live, run_jobs):
    """There is no switch: the form is on the Billing page of every paid plan."""
    from app.config import Settings

    await go_paid(client, db, live, run_jobs, seats=5)
    page = await read(client, "/app/billing")
    assert "Review change" in page and "we will change it for you" not in page
    assert "only for the days left until your renewal" in squash(page)
    assert "seat_changes_enabled" not in Settings.model_fields


async def test_fewer_seats_apply_from_the_next_renewal(
    client, db, owner, mail, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs, seats=7)

    response = await client.post("/app/billing/quote", data={"seats": "5"}, headers=live)
    text = squash(response.text)
    assert f"5 seats from {RENEWAL_TEXT}: ₹495 per month." in text
    assert "Until then you keep the 7 you have paid for" in text
    assert "Nothing extra is charged today" in text and "Today:" not in text

    new = await change_seats(client, db, live, run_jobs, 5)
    assert billing.created[-1] == Created(new, 5, RENEWAL, 0, "")
    # The month already paid for keeps its seven seats.
    assert (await organisation(db, owner.org_id)).paid_seats == 7
    assert await over_limit(db) == []
    assert billing.cancellations == [(old, False)]

    await end_cycle(client, db, billing, run_jobs, new, 5)
    assert (await organisation(db, owner.org_id)).paid_seats == 5
    assert await over_limit(db) == ["fay", "gus"]


async def test_a_second_change_replaces_the_first(
    client, db, owner, billing, live, run_jobs, on_day
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    first = await change_seats(client, db, live, run_jobs, 7)

    # Seven are covered and paid for now, so ten means three more.
    response = await client.post("/app/billing/quote", data={"seats": "10"}, headers=live)
    assert "From 7 to 10 seats." in squash(response.text) and "Today: ₹297" in response.text
    second = await change_seats(client, db, live, run_jobs, 10, at=T0 + 2000)

    assert billing.created[-1].upfront_amount == 3 * 9900
    by_id = {row.razorpay_subscription_id: row.status for row in await subscriptions(db)}
    assert by_id == {old: "cancelled", first: "cancelled", second: "authenticated"}
    assert billing.cancellations == [(old, False), (first, False)]
    assert (await organisation(db, owner.org_id)).paid_seats == 10
    # The paid-up month now covers ten: seven from before plus the three just bought.
    assert (await row_for(db, old)).covered_quantity == 10

    await end_cycle(client, db, billing, run_jobs, second, 10)
    assert (await organisation(db, owner.org_id)).paid_seats == 10


async def test_a_change_that_is_never_paid_leaves_the_plan_to_end_with_the_paid_month(
    client, db, owner, billing, live, run_jobs
):
    """The price of never having two subscriptions: the running one is cancelled
    before the new one is paid for, so walking away from the payment leaves the
    plan cancelled. The page says so, and buying again carries on."""
    old = await go_paid(client, db, live, run_jobs, seats=5)
    attempt = await checkout(client, db, live, 9)  # the payment window is closed without paying

    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 5)  # paid for, kept
    assert billing.cancellations == [(old, False)]
    row = await row_for(db, old)
    assert (row.status, row.paid_through) == ("cancelled", RENEWAL)
    page = await read(client, "/app/billing")
    assert "Your change is in place" not in page
    assert "cancelled to make way for the change of seats you started" in page
    assert "A payment was started and not finished" in page and RENEWAL_TEXT in page

    # Giving the change up: the plan simply ends with the month paid for.
    await client.post("/app/billing/cancel", headers=live)
    assert (await row_for(db, attempt)).status == "cancelled"
    assert open_at_razorpay(billing) == []
    page = await read(client, "/app/billing")
    assert "Your paid plan is cancelled" in page and "Paid plan ends" in page

    # Or carrying on after all: buying again, with nothing left to cancel first.
    quote = await client.post("/app/billing/quote", data={"seats": "9"}, headers=live)
    assert "your current subscription is cancelled" not in squash(quote.text)
    new = await change_seats(client, db, live, run_jobs, 9)
    assert open_at_razorpay(billing) == [new]
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 9)
    assert "Your change is in place" in await read(client, "/app/billing")


async def test_a_change_of_seats_never_leaves_two_subscriptions_open(
    client, db, owner, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    assert open_at_razorpay(billing) == [old]

    first = await change_seats(client, db, live, run_jobs, 7)
    assert open_at_razorpay(billing) == [first]
    # A second change, while the first is approved and waiting for the renewal.
    second = await change_seats(client, db, live, run_jobs, 6)
    assert open_at_razorpay(billing) == [second]
    # The seven seats were paid for this month and stay covered until it ends.
    assert (await organisation(db, owner.org_id)).paid_seats == 7

    await end_cycle(client, db, billing, run_jobs, second, 6)
    assert open_at_razorpay(billing) == [second]
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 6)


async def test_no_change_of_seats_while_the_running_subscription_cannot_be_cancelled(
    client, db, owner, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    created = len(billing.created)

    async def unreachable(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.cancel_subscription = unreachable
    response = await client.post("/app/billing/subscribe", data={"seats": "7"}, headers=live)
    assert "Simulated checkout" not in response.text and 'role="alert"' in response.text

    # Nothing new exists, and nothing has changed.
    assert len(billing.created) == created and open_at_razorpay(billing) == [old]
    row = await row_for(db, old)
    assert (row.status, row.paid_through) == ("active", None)
    assert [sub.razorpay_subscription_id for sub in await subscriptions(db)] == [old]
    assert "Your paid plan is cancelled" not in await read(client, "/app/billing")


async def test_if_the_new_subscription_cannot_be_created_the_cancellation_is_on_record(
    client, db, owner, billing, live, run_jobs
):
    """Razorpay cancels the running subscription and then fails. Our record must say
    what Razorpay now holds, and keep the month that was paid for."""
    old = await go_paid(client, db, live, run_jobs, seats=5)
    genuine = billing.create_subscription

    async def unreachable(**options):
        raise BillingUnavailable("down")

    billing.create_subscription = unreachable
    response = await client.post("/app/billing/subscribe", data={"seats": "7"}, headers=live)
    assert 'role="alert"' in response.text
    assert open_at_razorpay(billing) == []

    row = await row_for(db, old)
    assert (row.status, row.paid_through) == ("cancelled", RENEWAL)
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 5)
    page = await read(client, "/app/billing")
    assert "Your paid plan is cancelled" in page and RENEWAL_TEXT in page
    # The daily check finds nothing to correct.
    assert await reconcile_all(db, billing) == {"unchanged": 1}
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID

    billing.create_subscription = genuine
    # Whether Razorpay created anything is asked first. For the first minute after
    # the failed request, "nothing" is not enough to go on.
    await age_attempts(db)
    new = await change_seats(client, db, live, run_jobs, 7)
    assert open_at_razorpay(billing) == [new]
    assert (await organisation(db, owner.org_id)).paid_seats == 7


async def test_seat_changes_that_cannot_be_made_say_why(client, db, owner, live, run_jobs):
    sub_id = await go_paid(client, db, live, run_jobs, seats=7)

    async def refused(seats: str) -> str:
        response = await client.post("/app/billing/subscribe", data={"seats": seats}, headers=live)
        assert 'role="alert"' in response.text
        return response.text

    assert "You already have 7 seats" in await refused("7")
    assert len(await subscriptions(db)) == 1

    await deliver(client, event_body("subscription.pending", sub_id, "pending", at=T0 + 50))
    assert "being retried" in await refused("9")

    # About to renew: a following subscription could not start in time.
    soon = int(datetime.now(UTC).timestamp()) + 60
    await deliver(
        client, event_body("subscription.charged", sub_id, "active", at=T0 + 60, current_end=soon)
    )
    assert "about to renew" in await refused("9")
    assert len(await subscriptions(db)) == 1


async def test_a_second_live_subscription_is_retired_by_the_daily_check(
    client, db, owner, billing, live, run_jobs
):
    """Two live subscriptions cannot come about through the app any more. If they
    exist all the same, the older one is cancelled as soon as Razorpay allows."""
    old = await go_paid(client, db, live, run_jobs, seats=5)
    genuine = billing.cancel_subscription

    async def unreachable(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.cancel_subscription = unreachable
    new = await stray_second_subscription(client, db, billing, run_jobs, owner.org_id, 7)
    assert (await row_for(db, old)).status == "active"

    billing.cancel_subscription = genuine
    billing.put(RemoteSubscription(old, PLAN, "active", 5, RENEWAL, RENEWAL))
    billing.put(RemoteSubscription(new, PLAN, "authenticated", 7))
    await reconcile_all(db, billing)
    assert billing.cancellations == [(old, False)]
    row = await row_for(db, old)
    assert (row.status, row.paid_through) == ("cancelled", RENEWAL)
    assert (await organisation(db, owner.org_id)).paid_seats == 7


async def test_only_one_subscription_is_ever_left_alive_at_the_provider(
    client, db, owner, billing, live, run_jobs
):
    """Whatever the sequence of changes, Razorpay holds at most one subscription that
    could be charged, so a customer can never be charged twice for one month."""

    async def alive() -> list[str]:
        return [
            row.razorpay_subscription_id
            for row in await subscriptions(db)
            if row.status in ("authenticated", "active", "pending", "halted", "paused")
        ]

    first = await go_paid(client, db, live, run_jobs, seats=5)
    assert await alive() == [first]
    second = await change_seats(client, db, live, run_jobs, 7)
    assert await alive() == [second]
    third = await change_seats(client, db, live, run_jobs, 6, at=T0 + 2000)
    assert await alive() == [third]
    await end_cycle(client, db, billing, run_jobs, third, 6)
    assert await alive() == [third]
    await client.post("/app/billing/cancel", headers=live)
    assert await alive() == []
    # Every cancellation was immediate: none was left for Razorpay to do later.
    assert all(at_cycle_end is False for _, at_cycle_end in billing.cancellations)


async def test_seat_field_never_suggests_fewer_than_the_seats_held(
    client, db, owner, live, run_jobs
):
    await go_paid(client, db, live, run_jobs, seats=9)  # two more than the headcount
    assert 'name="seats" value="9"' in await read(client, "/app/billing")
    await change_seats(client, db, live, run_jobs, 12)
    assert 'name="seats" value="12"' in await read(client, "/app/billing")


# --- Webhooks -------------------------------------------------------------------------


async def test_webhook_with_a_bad_signature_is_rejected(client, db, owner, headers):
    sub_id = await checkout(client, db, headers)
    body = event_body("subscription.activated", sub_id, "active")
    for signature in ("", "0" * 64, sign("another-secret", body), sign(FAKE_KEY_SECRET, body)):
        assert (await deliver(client, body, signature=signature)).status_code == 400
    # A valid signature for a different body does not carry over.
    other = sign(FAKE_WEBHOOK_SECRET, event_body("subscription.activated", sub_id, "created"))
    assert (await deliver(client, body, signature=other)).status_code == 400

    assert await rows(db, BillingEvent) == []
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE


async def test_webhook_needs_no_session_or_csrf_token(client, db, owner, headers):
    sub_id = await checkout(client, db, headers)
    client.cookies.clear()
    response = await deliver(client, event_body("subscription.activated", sub_id, "active"))
    assert response.status_code == 200 and response.json() == {"status": "queued"}
    assert "set-cookie" not in response.headers


async def test_a_replayed_event_is_processed_once(client, db, owner, mail, live, run_jobs):
    sub_id = await checkout(client, db, live)
    body = event_body("subscription.activated", sub_id, "active")

    first = await deliver(client, body, event_id="evt_same")
    again = await deliver(client, body, event_id="evt_same")
    assert (first.json(), again.json()) == ({"status": "queued"}, {"status": "duplicate"})
    assert again.status_code == 200  # a 2xx stops Razorpay retrying

    (event,) = await rows(db, BillingEvent)
    assert (event.razorpay_event_id, event.event_type) == ("evt_same", "subscription.activated")
    assert event.processed_at is not None
    triggers = [row.trigger for row in await rows(db, Deployment)]
    assert triggers.count(DeploymentTrigger.PLAN_CHANGE) == 1


async def test_events_without_an_id_are_told_apart_by_their_body(client, db, owner, headers):
    sub_id = await checkout(client, db, headers)
    body = event_body("subscription.activated", sub_id, "active")
    assert (await deliver(client, body, event_id=None)).json() == {"status": "queued"}
    assert (await deliver(client, body, event_id=None)).json() == {"status": "duplicate"}
    later = event_body("subscription.charged", sub_id, "active", at=T0 + 5)
    assert (await deliver(client, later, event_id=None)).json() == {"status": "queued"}


async def test_an_older_event_does_not_undo_a_newer_one(client, db, owner, headers):
    sub_id = await checkout(client, db, headers)
    await deliver(client, event_body("subscription.halted", sub_id, "halted", at=T0 + 60))
    late = await deliver(client, event_body("subscription.activated", sub_id, "active", at=T0))
    assert late.status_code == 200

    assert (await row_for(db, sub_id)).status == "halted"
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE


async def test_an_ended_subscription_is_never_revived(client, db, owner, headers):
    sub_id = await checkout(client, db, headers)
    await deliver(client, event_body("subscription.cancelled", sub_id, "cancelled", at=T0))
    # Even a later-dated message cannot bring it back: Razorpay never restarts one.
    stray = await deliver(client, event_body("subscription.activated", sub_id, "active", at=T0 + 9))
    assert stray.status_code == 200
    assert (await row_for(db, sub_id)).status == "cancelled"
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE


async def test_events_that_are_not_ours_are_acknowledged_and_ignored(client, db, owner, headers):
    await checkout(client, db, headers)
    unknown = await deliver(client, event_body("subscription.activated", "sub_unknown", "active"))
    payment = json.dumps({"entity": "event", "event": "payment.captured", "payload": {}}).encode()
    other = await deliver(client, payment)
    broken = json.dumps(
        {"event": "subscription.activated", "payload": {"subscription": {"entity": {"id": 5}}}}
    ).encode()
    odd = await deliver(client, broken)
    assert [r.json() for r in (unknown, other, odd)] == [{"status": "queued"}] * 3
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    assert len(await rows(db, BillingEvent)) == 3


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"event": 5}', b'"text"'])
async def test_a_signed_body_that_is_not_an_event_is_rejected(client, db, body):
    assert (await deliver(client, body)).status_code == 400
    assert await rows(db, BillingEvent) == []


async def test_oversized_webhook_is_refused(client, db):
    assert (await deliver(client, b"x" * (600 * 1024))).status_code == 413


async def test_stored_events_hold_no_payment_details(client, db, owner, headers):
    sub_id = await checkout(client, db, headers)
    await deliver(client, event_body("subscription.charged", sub_id, "active"))
    (event,) = await rows(db, BillingEvent)
    stored = json.dumps(event.payload)
    assert sub_id in stored
    assert "payer@acme.test" not in stored and "4366" not in stored and "payment" not in stored


async def test_a_failed_charge_keeps_the_plan_while_it_is_retried(
    client, db, owner, live, run_jobs
):
    sub_id = await go_paid(client, db, live, run_jobs)
    await deliver(client, event_body("subscription.pending", sub_id, "pending", at=T0 + 50))
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)
    assert "last charge failed and is being retried" in await read(client, "/app/billing")

    # Paid again on a retry.
    await deliver(client, event_body("subscription.charged", sub_id, "active", at=T0 + 90))
    assert "being retried" not in await read(client, "/app/billing")


async def test_buying_again_after_a_halt_stops_the_old_subscription(
    client, db, owner, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs)
    await deliver(client, event_body("subscription.halted", old, "halted", at=T0 + 50))

    # A halted subscription can still be revived and charged, and it gives no plan.
    # So it is closed, with Razorpay's confirmation, before a new one is even created.
    new = await checkout(client, db, live, 7)
    assert billing.cancellations == [(old, False)]
    assert (await row_for(db, old)).status == "cancelled"
    body = event_body("subscription.activated", new, "active", at=T0 + 60)
    assert (await deliver(client, body)).json() == {"status": "queued"}
    assert billing.cancellations == [(old, False)]  # nothing more to stop
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID


@pytest.mark.parametrize("state", ["halted", "paused"])
async def test_no_fresh_purchase_while_an_older_subscription_cannot_be_closed(
    client, db, owner, billing, live, run_jobs, state
):
    """This is a first purchase as far as the plan goes, but Razorpay still holds a
    subscription it could start again."""
    old = await go_paid(client, db, live, run_jobs)
    await deliver(client, event_body(f"subscription.{state}", old, state, at=T0 + 50))
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    created = len(billing.created)

    genuine = billing.cancel_subscription

    async def unreachable(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.cancel_subscription = unreachable
    response = await client.post("/app/billing/subscribe", data={"seats": 7}, headers=live)
    assert "Simulated checkout" not in response.text and 'role="alert"' in response.text
    assert len(billing.created) == created  # nothing new at Razorpay
    assert [row.razorpay_subscription_id for row in await subscriptions(db)] == [old]
    assert (await row_for(db, old)).status == state

    # Once Razorpay confirms the old one is closed, the purchase goes ahead.
    billing.cancel_subscription = genuine
    new = await checkout(client, db, live, 7)
    assert billing.cancellations == [(old, False)]
    assert {row.razorpay_subscription_id: row.status for row in await subscriptions(db)} == {
        old: "cancelled",
        new: "created",
    }


# --- Cancelling -----------------------------------------------------------------------


async def test_cancelling_keeps_the_plan_until_the_cycle_ends(
    client, db, owner, mail, billing, limit, live, run_jobs
):
    sub_id = await go_paid(client, db, live, run_jobs)
    mail.writes.clear()

    response = await client.post("/app/billing/cancel", headers=live)
    assert response.headers["HX-Redirect"] == "/app/billing"
    # Cancelled at Razorpay at once: nothing more can be charged. The month already
    # paid for is honoured on our side.
    assert billing.cancellations == [(sub_id, False)]
    row = await row_for(db, sub_id)
    assert (row.status, row.paid_through) == ("cancelled", RENEWAL)
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)
    await run_jobs()
    assert mail.writes == []
    page = await read(client, "/app/billing")
    assert "Your paid plan is cancelled" in page and "Paid plan ends" in page
    assert 'hx-post="/app/billing/cancel"' not in page  # nothing left to cancel

    # The paid month runs out.
    await end_cycle(client, db, billing, run_jobs, None)
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.FREE, None)
    assert "Powered by" in mail.signature("admin@acme.test")
    assert await over_limit(db) == ["fay", "gus"]


async def test_cancelling_also_drops_a_seat_change_but_keeps_the_seats_paid_for(
    client, db, owner, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    new = await change_seats(client, db, live, run_jobs, 7)
    page = await read(client, "/app/billing")
    assert (
        f'You keep the paid plan and your seats until <strong class="text-slate-900">{RENEWAL_TEXT}'
        in page
    )
    assert "The change of seats waiting for your next renewal is cancelled too" in page

    await client.post("/app/billing/cancel", headers=live)
    assert billing.cancellations == [(old, False), (new, False)]
    by_id = {row.razorpay_subscription_id: row.status for row in await subscriptions(db)}
    assert by_id == {old: "cancelled", new: "cancelled"}
    # The two extra seats were paid for this month, so they stay until it ends.
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)
    assert "Your paid plan is cancelled" in await read(client, "/app/billing")

    await end_cycle(client, db, billing, run_jobs, None)
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE


async def test_carrying_on_after_cancelling_means_choosing_seats_again(
    client, db, owner, billing, live, run_jobs
):
    await go_paid(client, db, live, run_jobs, seats=7)
    await client.post("/app/billing/cancel", headers=live)

    # The same number is fine now: it is a new subscription from the renewal on.
    response = await client.post("/app/billing/quote", data={"seats": "7"}, headers=live)
    assert f"7 seats from {RENEWAL_TEXT}" in squash(response.text)
    new = await change_seats(client, db, live, run_jobs, 7)
    page = await read(client, "/app/billing")
    assert "Your paid plan is cancelled" not in page and "Your change is in place" in page

    await end_cycle(client, db, billing, run_jobs, new, 7)
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID


async def test_cancelling_before_the_first_cycle_ends_the_plan_at_once(
    client, db, owner, billing, headers
):
    sub_id = await checkout(client, db, headers)
    await deliver(client, event_body("subscription.authenticated", sub_id, "authenticated"))
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID

    await client.post("/app/billing/cancel", headers=headers)
    assert billing.cancellations == [(sub_id, False)]
    assert (await row_for(db, sub_id)).status == "cancelled"
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.FREE, None)


async def test_cancel_reports_a_provider_failure_and_changes_nothing(
    client, db, owner, billing, live, run_jobs
):
    sub_id = await go_paid(client, db, live, run_jobs)
    billing.fail_with = BillingUnavailable("down")
    response = await client.post("/app/billing/cancel", headers=live)
    assert "could not be reached" in response.text
    row = await row_for(db, sub_id)
    assert (row.status, row.paid_through) == ("active", None)


async def test_cancel_without_a_paid_plan_is_harmless(client, db, owner, billing, headers):
    response = await client.post("/app/billing/cancel", headers=headers)
    assert response.headers["HX-Redirect"] == "/app/billing"
    assert billing.cancellations == []


# --- Checking with the provider -------------------------------------------------------


async def test_checking_with_the_provider_says_what_it_found(
    client, db, owner, billing, headers, monkeypatch
):
    monkeypatch.setattr(get_settings(), "billing_mode", "real")  # the button is hidden in fake mode
    response = await client.post("/app/billing/subscribe", data={"seats": "7"}, headers=headers)
    assert "HX-Trigger-After-Settle" in response.headers
    sub_id = (await subscriptions(db))[0].razorpay_subscription_id
    assert "Paid but not showing?" in await read(client, "/app/billing")

    # Nothing paid yet: the page says so instead of silently reloading.
    response = await client.post("/app/billing/refresh", headers=headers)
    assert response.headers["HX-Redirect"] == "/app/billing?checked=1"
    page = await read(client, "/app/billing?checked=1")
    assert "Checked with the payment provider just now" in page
    assert "waiting for payment" in page and "No payment has been made on it yet" in page

    # Paid at the provider: the same button brings the plan and its details in.
    billing.put(RemoteSubscription(sub_id, PLAN, "active", 7, RENEWAL, RENEWAL))
    await client.post("/app/billing/refresh", headers=headers)
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID
    page = await read(client, "/app/billing?checked=1")
    assert "reports your subscription as: <strong" in page and ">active</strong>" in page
    assert "Refresh these details from the payment provider" in page
    assert "Paid but not showing?" not in page
    # The note only appears straight after a check.
    assert "Checked with the payment provider" not in await read(client, "/app/billing")


async def test_check_after_a_seat_change_describes_the_new_subscription(
    client, db, owner, billing, live, run_jobs, monkeypatch
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    new = await change_seats(client, db, live, run_jobs, 7)
    billing.put(RemoteSubscription(new, PLAN, "authenticated", 7))

    await client.post("/app/billing/refresh", headers=live)
    page = await read(client, "/app/billing?checked=1")
    # The old one is cancelled at the provider on purpose; the note must not say
    # "cancelled" as if something had gone wrong.
    assert "Your new subscription for <strong" in page
    assert f"is approved and starts on {RENEWAL_TEXT}" in page
    assert "reports your subscription as" not in page
    assert (await row_for(db, old)).status == "cancelled"

    await client.post("/app/billing/cancel", headers=live)
    page = await read(client, "/app/billing?checked=1")
    assert (
        f"Your subscription is cancelled there, and your paid plan lasts until {RENEWAL_TEXT}"
        in page
    )


async def test_checking_without_a_subscription_does_nothing(client, owner, headers):
    response = await client.post("/app/billing/refresh", headers=headers)
    assert response.headers["HX-Redirect"] == "/app/billing"
    assert "Checked with" not in await read(client, "/app/billing?checked=1")


async def test_daily_check_changes_nothing_when_all_is_in_order(
    client, db, owner, billing, live, run_jobs
):
    sub_id = await go_paid(client, db, live, run_jobs)
    billing.put(RemoteSubscription(sub_id, PLAN, "active", 7, RENEWAL, RENEWAL))
    assert await reconcile_all(db, billing) == {"unchanged": 1}
    assert billing.cancellations == []


async def test_daily_check_catches_a_missed_webhook(
    client, db, owner, mail, billing, live, run_jobs
):
    sub_id = await go_paid(client, db, live, run_jobs)
    # Razorpay halted the subscription, and that webhook never reached us.
    billing.put(RemoteSubscription(sub_id, PLAN, "halted", 7))
    mail.writes.clear()

    assert await reconcile_all(db, billing) == {"changed": 1}
    await run_jobs()
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    assert "Powered by" in mail.signature("admin@acme.test")


async def test_daily_check_survives_the_provider_being_down(
    client, db, owner, billing, live, run_jobs
):
    await go_paid(client, db, live, run_jobs)
    billing.fail_with = BillingUnavailable("down")
    assert await reconcile_all(db, billing) == {"unreachable": 1}
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID


async def test_an_unpaid_attempt_is_checked_until_razorpay_says_it_has_ended(
    client, db, owner, billing, headers
):
    sub_id = await checkout(client, db, headers)  # created, never paid
    assert await reconcile_all(db, billing) == {"unchanged": 1}
    # However old it is: until it has ended at Razorpay it can still be paid.
    async with db.session() as session:
        await session.execute(
            update(Subscription).values(created_at=datetime.now(UTC) - timedelta(days=40))
        )
        await session.commit()
    assert await reconcile_all(db, billing) == {"unchanged": 1}

    # Razorpay lets it expire (it was created with an expiry). That is the end of it.
    billing.put(RemoteSubscription(sub_id, PLAN, "expired", 7))
    assert await reconcile_all(db, billing) == {"unchanged": 1}
    assert (await row_for(db, sub_id)).status == "expired"
    assert await reconcile_all(db, billing) == {}


# --- Access ---------------------------------------------------------------------------

POSTS = [
    "/app/billing/quote",
    "/app/billing/subscribe",
    "/app/billing/confirm",
    "/app/billing/refresh",
    "/app/billing/cancel",
    "/dev/billing/pay",
    "/dev/billing/simulate",
]


@pytest.mark.parametrize("path", POSTS)
async def test_billing_changes_require_csrf_token(client, db, owner, path):
    sign_in(client, owner)
    data = {"event": "cycle_ended", "seats": "7"}
    assert (await client.post(path, data=data, headers=HTMX)).status_code == 403
    assert await subscriptions(db) == []


@pytest.mark.parametrize("path", POSTS)
async def test_billing_changes_require_sign_in(client, path):
    signed_out = {**sign_in(client, None), **HTMX}
    data = {"event": "cycle_ended", "seats": "7"}
    response = await client.post(path, data=data, headers=signed_out)
    assert response.status_code == 401 and response.headers["HX-Redirect"] == "/signup"


async def test_billing_is_kept_apart_between_organisations(
    app, client, db, owner, billing, live, run_jobs, make_owner
):
    await go_paid(client, db, live, run_jobs)
    globex = await make_owner("admin@globex.test")
    globex_headers = {**sign_in(client, globex), **HTMX}

    page = await read(client, "/app/billing")
    assert re.search(r">\s*Free\s*</p>", page) and "Cancel paid plan" not in page
    await client.post("/app/billing/cancel", headers=globex_headers)
    assert billing.cancellations == []
    # Globex buying seats does not touch Acme's subscription.
    await checkout(client, db, globex_headers, 6)
    assert billing.cancellations == []
    assert (await organisation(db, owner.org_id)).paid_seats == 7
    assert (await organisation(db, globex.org_id)).plan == Plan.FREE


async def test_billing_page_stays_reachable_after_the_connection_is_lost(
    client, db, owner, headers
):
    async with db.session() as session:
        (await session.get(Organization, owner.org_id)).status = "disconnected"
        await session.commit()
    assert (await client.get("/app/billing")).status_code == 200


# --- Test billing mode ----------------------------------------------------------------


async def test_simulated_payment_seat_change_and_events(
    client, db, owner, mail, limit, live, run_jobs
):
    async def post(path: str, **data):
        return await client.post(path, data=data, headers=live)

    await post("/app/billing/subscribe", seats="5")
    paid = await post("/dev/billing/pay")
    assert paid.headers["HX-Redirect"] == "/app/billing"
    await run_jobs()
    assert (await organisation(db, owner.org_id)).paid_seats == 5
    assert "Powered by" not in mail.signature("admin@acme.test")
    assert "Simulate what the payment provider reports" in await read(client, "/app/billing")

    # Two more seats: approved now, billed from the renewal.
    await post("/app/billing/subscribe", seats="7")
    await post("/dev/billing/pay")
    await run_jobs()
    assert (await organisation(db, owner.org_id)).paid_seats == 7
    assert [row.status for row in await subscriptions(db)] == ["cancelled", "authenticated"]
    assert "Your change is in place" in await read(client, "/app/billing")

    await post("/dev/billing/simulate", event="cycle_ended")
    assert [row.status for row in await subscriptions(db)] == ["cancelled", "active"]
    assert (await organisation(db, owner.org_id)).paid_seats == 7

    await post("/dev/billing/simulate", event="charge_failed")
    assert (await subscriptions(db))[-1].status == "pending"
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID
    await post("/dev/billing/simulate", event="retries_exhausted")
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    assert (await post("/dev/billing/simulate", event="x")).status_code == 400


async def test_simulated_cycle_end_after_a_cancellation(client, db, owner, live, run_jobs):
    await client.post("/app/billing/subscribe", data={"seats": "7"}, headers=live)
    await client.post("/dev/billing/pay", headers=live)
    await client.post("/app/billing/cancel", headers=live)
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID
    await client.post("/dev/billing/simulate", data={"event": "cycle_ended"}, headers=live)
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    assert (await subscriptions(db))[0].status == "cancelled"


# --- Public pages ---------------------------------------------------------------------


async def test_pricing_page(client, limit):
    page = await read(client, "/pricing")
    assert "$1 per user per month" in page
    assert "up to 5" in page and "Powered by FooterPilot" in page
    assert "You choose the number of seats" in page
    assert 'href="/pricing"' in await read(client, "/")
    assert "/pricing</loc>" in await read(client, "/sitemap.xml")
    assert "Disallow: /webhooks/" in await read(client, "/robots.txt")


async def test_pricing_page_without_a_configured_price(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "price_display", "")
    assert "Per seat, per month" in await read(client, "/pricing")


# --- The Razorpay gateway (SDK mocked) ------------------------------------------------


class _Recorder:
    """Stands in for one of the SDK's resources and records each call."""

    def __init__(self, answer=None, error: Exception | None = None) -> None:
        self.calls: list[tuple] = []
        self.answer = answer or {"id": "sub_1", "status": "created", "plan_id": "plan_x"}
        self.error = error

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if self.error is not None:
                raise self.error
            return self.answer

        return call


@pytest.fixture
def razorpay_gateway():
    gateway = RazorpayGateway("rzp_test_key", "key-secret", "hook-secret", "plan_x")
    gateway._client.plan = _Recorder({"item": {"amount": 9900, "currency": "INR"}})
    return gateway


async def test_razorpay_plan_price_is_read_once(razorpay_gateway):
    assert await razorpay_gateway.plan_price() == PlanPrice(9900, "INR")
    assert await razorpay_gateway.plan_price() == PlanPrice(9900, "INR")
    ((name, args, _),) = razorpay_gateway._client.plan.calls
    assert (name, args) == ("fetch", ("plan_x",))


@pytest.mark.parametrize(
    "answer",
    [{}, {"item": {}}, {"item": {"amount": "99", "currency": "INR"}}, {"item": {"amount": 0}}],
)
async def test_razorpay_plan_price_rejects_an_unexpected_answer(razorpay_gateway, answer):
    razorpay_gateway._client.plan = _Recorder(answer or {"x": 1})
    with pytest.raises(BillingUnavailable):
        await razorpay_gateway.plan_price()


async def test_razorpay_create_sends_the_documented_fields(razorpay_gateway):
    recorder = _Recorder({"id": "sub_9", "status": "created", "plan_id": "plan_x", "quantity": 4})
    razorpay_gateway._client.subscription = recorder
    remote = await razorpay_gateway.create_subscription(quantity=4, notes={"org_id": "o1"})

    ((name, args, kwargs),) = recorder.calls
    assert name == "create" and kwargs == {"timeout": 20}
    # Starts at approval: no start date and no upfront amount.
    assert args[0] == {
        "plan_id": "plan_x",
        "total_count": TOTAL_MONTHLY_CYCLES,
        "quantity": 4,
        "customer_notify": True,
        "notes": {"org_id": "o1"},
    }
    assert (remote.id, remote.status, remote.quantity) == ("sub_9", "created", 4)
    assert razorpay_gateway.key_id == "rzp_test_key"


async def test_razorpay_create_for_a_seat_change(razorpay_gateway):
    recorder = _Recorder({"id": "sub_9", "status": "created", "plan_id": "plan_x", "quantity": 9})
    razorpay_gateway._client.subscription = recorder
    await razorpay_gateway.create_subscription(
        quantity=9, notes={}, start_at=RENEWAL, upfront_amount=19800, upfront_label="2 extra seats"
    )
    data = recorder.calls[0][1][0]
    assert data["start_at"] == T0 + MONTH
    # The one-time amount, in the plan's own currency and smallest unit.
    assert data["addons"] == [
        {"item": {"name": "2 extra seats", "amount": 19800, "currency": "INR"}}
    ]

    await razorpay_gateway.create_subscription(quantity=3, notes={}, start_at=RENEWAL)
    assert "addons" not in recorder.calls[1][1][0]


async def test_razorpay_cancel_and_fetch_calls(razorpay_gateway):
    recorder = _Recorder({"id": "sub_9", "status": "active", "plan_id": "plan_x", "quantity": 4})
    razorpay_gateway._client.subscription = recorder
    await razorpay_gateway.cancel_subscription("sub_9", at_cycle_end=True)
    await razorpay_gateway.cancel_subscription("sub_9", at_cycle_end=False)
    await razorpay_gateway.fetch_subscription("sub_9")
    assert [(name, args) for name, args, _ in recorder.calls] == [
        ("cancel", ("sub_9", {"cancel_at_cycle_end": True})),
        ("cancel", ("sub_9", {"cancel_at_cycle_end": False})),
        ("fetch", ("sub_9", {})),
    ]


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (razorpay.errors.BadRequestError("no billing cycle is going on"), BillingRefused),
        # The rate limit arrives as a bad request: it is "later", not "no".
        (razorpay.errors.BadRequestError("Too many requests"), BillingUnavailable),
        (razorpay.errors.ServerError("oops"), BillingUnavailable),
        (razorpay.errors.GatewayError("bank down"), BillingUnavailable),
        (requests.ConnectionError("no route"), BillingUnavailable),
        (requests.Timeout("slow"), BillingUnavailable),
    ],
)
async def test_razorpay_errors_are_translated(razorpay_gateway, raised, expected):
    razorpay_gateway._client.subscription = _Recorder(error=raised)
    with pytest.raises(expected):
        await razorpay_gateway.cancel_subscription("sub_9", at_cycle_end=True)


async def test_razorpay_unexpected_answer_is_not_trusted(razorpay_gateway):
    razorpay_gateway._client.subscription = _Recorder({"error": "html page"})
    with pytest.raises(BillingUnavailable):
        await razorpay_gateway.fetch_subscription("sub_9")


def test_razorpay_signatures(razorpay_gateway):
    payment = sign("key-secret", b"pay_1|sub_9")
    assert razorpay_gateway.verify_payment("sub_9", "pay_1", payment) is True
    assert razorpay_gateway.verify_payment("sub_other", "pay_1", payment) is False
    assert razorpay_gateway.verify_payment("sub_9", "pay_1", "") is False

    body = '{"event":"subscription.charged","name":"Zoë"}'.encode()
    assert razorpay_gateway.verify_webhook(body, sign("hook-secret", body)) is True
    assert razorpay_gateway.verify_webhook(body + b" ", sign("hook-secret", body)) is False
    assert razorpay_gateway.verify_webhook(body, sign("key-secret", body)) is False
    assert razorpay_gateway.verify_webhook(b"\xff\xfe", "abc") is False


def test_parse_subscription():
    remote = parse_subscription(
        {
            "id": "sub_1",
            "status": "active",
            "plan_id": "plan_x",
            "quantity": 3,
            "current_start": T0,
            "current_end": None,
        }
    )
    assert remote == RemoteSubscription(
        "sub_1", "plan_x", "active", 3, datetime.fromtimestamp(T0, tz=UTC), None
    )
    assert parse_subscription({"id": "s", "status": "created"}).quantity == 1
    for broken in ({}, {"id": "s"}, {"id": 5, "status": "active"}):
        with pytest.raises(ValueError, match="subscription"):
            parse_subscription(broken)


async def test_scheduled_billing_task_is_registered():
    from app.tasks import periodic

    assert periodic.daily_billing.name == "periodic.daily_billing"


async def test_overview_of_subscriptions(client, db, owner, live, run_jobs):
    async def view():
        async with db.session() as session:
            return await billing_service.overview(session, owner.org_id)

    empty = await view()
    assert (empty.current, empty.upcoming, empty.latest) == (None, None, None)
    old = await go_paid(client, db, live, run_jobs, seats=5)
    new = await change_seats(client, db, live, run_jobs, 7)
    both = await view()
    assert both.current.razorpay_subscription_id == old
    assert both.upcoming.razorpay_subscription_id == new
    assert both.cancelled_by_admin is False


# --- Nothing is forgotten, and one thing at a time ----------------------------------------


async def queued(job_queue, task_name: str) -> list[dict]:
    """The arguments of the jobs of one kind that are waiting to run."""
    return [
        job["args"]
        for job in job_queue.jobs.values()
        if job["task_name"] == task_name and job["status"] == "todo"
    ]


async def test_no_second_attempt_is_opened_while_the_first_cannot_be_cancelled(
    client, db, owner, billing, headers, run_jobs, monkeypatch
):
    first = await checkout(client, db, headers, 7)
    working = billing.cancel_subscription

    async def unreachable(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    monkeypatch.setattr(billing, "cancel_subscription", unreachable)
    response = await client.post("/app/billing/subscribe", data={"seats": "9"}, headers=headers)
    # Two open payment windows could both be paid, so the second is not created.
    assert "could not be reached" in response.text and "Simulated checkout" not in response.text
    assert len(billing.created) == 1
    (row,) = await subscriptions(db)
    assert (row.razorpay_subscription_id, row.status) == (first, "created")

    # The first attempt is still on record, and is recognised if it is paid.
    monkeypatch.setattr(billing, "cancel_subscription", working)
    await deliver(client, event_body("subscription.activated", first, "active"))
    await run_jobs()
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)


async def test_a_refusal_to_cancel_counts_only_if_razorpay_says_it_has_ended(
    client, db, owner, billing, headers, monkeypatch
):
    first = await checkout(client, db, headers, 7)

    async def refuse(subscription_id, *, at_cycle_end):
        raise BillingRefused("this subscription cannot be cancelled")

    monkeypatch.setattr(billing, "cancel_subscription", refuse)
    # Refused, and Razorpay still shows it as open: nothing new is created.
    response = await client.post("/app/billing/subscribe", data={"seats": "9"}, headers=headers)
    assert "Simulated checkout" not in response.text and len(billing.created) == 1

    # Refused because it had already expired there: that is as good as cancelled.
    billing.put(RemoteSubscription(first, PLAN, "expired", 7))
    response = await client.post("/app/billing/subscribe", data={"seats": "9"}, headers=headers)
    assert "Simulated checkout" in response.text
    assert (await row_for(db, first)).status == "expired"


async def test_the_browser_confirmation_succeeds_when_the_webhook_got_there_first(
    client, db, owner, billing, headers, run_jobs
):
    sub_id = await checkout(client, db, headers, 7)
    billing.put(
        RemoteSubscription(sub_id, PLAN, "active", 7, RENEWAL - timedelta(days=30), RENEWAL)
    )
    # The worker applies the webhook before the payment window reports back.
    await deliver(client, event_body("subscription.activated", sub_id, "active"))
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID

    data = {
        "razorpay_payment_id": "pay_1",
        "razorpay_signature": sign(FAKE_KEY_SECRET, f"pay_1|{sub_id}".encode()),
    }
    response = await client.post("/app/billing/confirm", data=data, headers=headers)
    assert "could not be verified" not in response.text
    assert response.headers["HX-Redirect"] == "/app/billing"

    # A signature for some other subscription is still refused.
    data["razorpay_signature"] = sign(FAKE_KEY_SECRET, b"pay_1|sub_someone_elses")
    response = await client.post("/app/billing/confirm", data=data, headers=headers)
    assert "could not be verified" in response.text


async def test_two_checkouts_at_once_leave_one_open_attempt(app, db, owner, billing, headers):
    """Two tabs at the same moment. Without the lock both would see "no attempt yet"
    and Razorpay would hold two subscriptions waiting to be paid. The one that
    finds the other already under way gives way to it."""

    async def start(seats: int) -> None:
        async with db.session() as session:
            organization = await session.get(Organization, owner.org_id)
            await billing_service.start_checkout(session, billing, organization, seats)

    results = await asyncio.gather(start(7), start(8), return_exceptions=True)
    refused = [result for result in results if result is not None]
    assert all(isinstance(result, billing_service.SeatsRefused) for result in refused), results
    assert len(refused) <= 1
    # However they interleaved: one subscription waiting at Razorpay, and on record.
    waiting = [row for row in await subscriptions(db) if row.status == "created"]
    assert [row.razorpay_subscription_id for row in waiting] == open_at_razorpay(billing)
    assert len(waiting) == 1
    async with db.session() as session:
        assert await billing_service._open_attempts(session, owner.org_id) == []


async def test_a_first_payment_nobody_told_us_about_is_found_by_the_daily_check(
    client, db, owner, billing, live, run_jobs, mail
):
    # The webhook never arrived and the browser never reported back.
    sub_id = await checkout(client, db, live, 7)
    billing.put(
        RemoteSubscription(sub_id, PLAN, "active", 7, RENEWAL - timedelta(days=30), RENEWAL)
    )

    assert await reconcile_all(db, billing) == {"changed": 1}
    await run_jobs()
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)
    assert "Powered by" not in mail.signature("admin@acme.test")


# --- The webhook answers at once; the worker does the work ----------------------------------


async def test_the_webhook_stores_the_event_without_calling_razorpay(
    client, db, owner, billing, headers, job_queue
):
    sub_id = await checkout(client, db, headers, 7)
    body = event_body("subscription.activated", sub_id, "active")
    request_headers = {
        "X-Razorpay-Signature": sign(FAKE_WEBHOOK_SECRET, body),
        "X-Razorpay-Event-Id": "evt_stored",
    }
    # Razorpay is unreachable, and it makes no difference to the answer.
    billing.fail_with = BillingUnavailable("down")
    response = await client.post(WEBHOOK, content=body, headers=request_headers)
    assert (response.status_code, response.json()) == (200, {"status": "queued"})
    # Stored, handed to the worker, and nothing applied yet.
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    assert len(await queued(job_queue, "billing.process_event")) == 1

    # Sent again before the worker got to it: handed on once more, not skipped. This
    # is how an event survives a job that was lost.
    again = await client.post(WEBHOOK, content=body, headers=request_headers)
    assert again.json() == {"status": "queued"}
    assert len(await queued(job_queue, "billing.process_event")) == 1  # the same job

    billing.fail_with = None
    await run_queue(client, "billing")
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID
    # Once applied, a repeat is recognised and skipped.
    final = await client.post(WEBHOOK, content=body, headers=request_headers)
    assert final.json() == {"status": "duplicate"}
    assert await queued(job_queue, "billing.process_event") == []


async def test_an_event_whose_job_was_lost_is_handed_on_by_the_daily_check(
    client, db, owner, billing, headers, job_queue
):
    sub_id = await checkout(client, db, headers, 7)
    body = event_body("subscription.activated", sub_id, "active")
    async with db.session() as session:
        stored = await billing_service.store_event(
            session, billing, body, sign(FAKE_WEBHOOK_SECRET, body), "evt_lost"
        )
        assert stored is not None
        # Stored a while ago, and no job exists for it.
        await session.execute(
            update(BillingEvent).values(received_at=datetime.now(UTC) - timedelta(hours=1))
        )
        await session.commit()
    assert await queued(job_queue, "billing.process_event") == []

    await reconcile_all(db, billing)
    assert await queued(job_queue, "billing.process_event") == [{"event_id": str(stored)}]
    await run_queue(client, "billing")
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID


async def test_applying_an_event_twice_changes_nothing_the_second_time(
    client, db, owner, billing, headers
):
    sub_id = await checkout(client, db, headers, 7)
    body = event_body("subscription.activated", sub_id, "active")
    async with db.session() as session:
        stored = await billing_service.store_event(
            session, billing, body, sign(FAKE_WEBHOOK_SECRET, body), "evt_twice"
        )
    assert await billing_tasks.process_event(db, billing, stored) == "applied"
    assert await billing_tasks.process_event(db, billing, stored) == "duplicate"


# --- A cancellation that failed is chased, and shown ----------------------------------------


async def test_a_failed_cancellation_is_shown_and_chased_until_it_succeeds(
    client, db, owner, billing, live, run_jobs, job_queue, monkeypatch
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    working = billing.cancel_subscription

    async def unreachable(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    monkeypatch.setattr(billing, "cancel_subscription", unreachable)
    new = await stray_second_subscription(client, db, billing, run_jobs, owner.org_id, 7)

    # Two subscriptions could now be charged. It is not hidden, and it is chased.
    async with db.session() as session:
        assert await billing_service.unsettled(session, owner.org_id) is True
    page = await read(client, "/app/billing")
    assert "An earlier subscription is still being cancelled" in page
    assert await queued(job_queue, "billing.settle") == [{"org_id": str(owner.org_id)}]

    # What Razorpay says about the two, when asked.
    billing.put(RemoteSubscription(old, PLAN, "active", 5, RENEWAL - timedelta(days=30), RENEWAL))
    billing.put(RemoteSubscription(new, PLAN, "authenticated", 7))
    # Still unreachable for cancelling: not settled, so the job will be tried again.
    assert await billing_tasks.settle(db, billing, owner.org_id) is False
    assert (await row_for(db, old)).status == "active"

    monkeypatch.setattr(billing, "cancel_subscription", working)
    assert await billing_tasks.settle(db, billing, owner.org_id) is True
    assert (old, False) in billing.cancellations
    assert (await row_for(db, old)).status == "cancelled"
    assert (await organisation(db, owner.org_id)).paid_seats == 7
    assert "still being cancelled" not in await read(client, "/app/billing")


async def test_a_payment_for_a_subscription_not_on_record_is_reported(
    client, db, owner, billing, headers, caplog
):
    # Named as ours and being paid, but we have no row for it.
    body = event_body(
        "subscription.charged", "sub_unknown", "active", notes={"org_id": str(owner.org_id)}
    )
    assert (await deliver(client, body)).json() == {"status": "queued"}
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert any("not on record" in record.getMessage() for record in errors)
    assert str(owner.org_id) in caplog.text
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE

    # Someone else's subscription on the same Razorpay account is no cause for alarm.
    caplog.clear()
    await deliver(client, event_body("subscription.charged", "sub_other", "active"))
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


# --- Waiting for a payment does not go on for ever -------------------------------------------


async def test_the_page_stops_waiting_and_says_so(client, db, owner, billing, headers):
    await checkout(client, db, headers, 7)
    response = await client.get("/app/billing/activation", headers=headers)
    assert "Updating your plan" in response.text and "hx-get" in response.text

    async with db.session() as session:
        await session.execute(
            update(Subscription).values(created_at=datetime.now(UTC) - timedelta(minutes=11))
        )
        await session.commit()
    fetches = len(billing.subscriptions)
    response = await client.get("/app/billing/activation", headers=headers)
    assert "The payment has not been confirmed yet" in response.text
    # No more polling, and Razorpay was not asked again.
    assert 'hx-get="/app/billing/activation"' not in response.text
    assert 'hx-post="/app/billing/refresh"' in response.text  # "Check again now"
    assert len(billing.subscriptions) == fetches


# --- Cancelling leaves nothing payable -----------------------------------------------------


async def test_cancelling_the_plan_also_closes_an_attempt_waiting_for_payment(
    client, db, owner, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    attempt = await checkout(client, db, live, 7)  # a change of seats, not paid yet
    assert billing.cancellations == [(old, False)]  # the change itself closed the old one

    await client.post("/app/billing/cancel", headers=live)
    # Now the open attempt as well: nothing can be paid or charged any more.
    assert billing.cancellations == [(old, False), (attempt, False)]
    assert open_at_razorpay(billing) == []
    assert {row.razorpay_subscription_id: row.status for row in await subscriptions(db)} == {
        old: "cancelled",
        attempt: "cancelled",
    }
    async with db.session() as session:
        assert await billing_service.awaiting_payment(session, owner.org_id) is None


async def test_cancelling_is_not_reported_done_while_an_attempt_is_still_payable(
    client, db, owner, billing, live, run_jobs, monkeypatch
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    attempt = await stray_attempt(db, billing, owner.org_id, 7)
    working = billing.cancel_subscription

    async def only_the_plan(subscription_id, *, at_cycle_end):
        if subscription_id == attempt:
            raise BillingUnavailable("down")
        return await working(subscription_id, at_cycle_end=at_cycle_end)

    monkeypatch.setattr(billing, "cancel_subscription", only_the_plan)
    response = await client.post("/app/billing/cancel", headers=live)
    assert "could not be reached" in response.text
    # Nothing was cancelled: the attempt comes first, and it failed.
    assert (await row_for(db, old)).status == "active"
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID
    assert "Your paid plan is cancelled" not in await read(client, "/app/billing")

    monkeypatch.setattr(billing, "cancel_subscription", working)
    await client.post("/app/billing/cancel", headers=live)
    assert {row.status for row in await subscriptions(db)} == {"cancelled"}


# --- An unpaid subscription does not stay payable for ever ----------------------------------


async def test_a_new_subscription_can_only_be_approved_for_an_hour(
    client, db, owner, billing, live, run_jobs
):
    before = datetime.now(UTC)
    first = await checkout(client, db, live, 5)
    expiry = billing.expiries[first]
    assert before + timedelta(minutes=59) < expiry < before + timedelta(minutes=61)

    # A change of seats must be approved before the renewal it starts at.
    billing.put(RemoteSubscription(first, PLAN, "active", 5))
    soon = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=20)
    async with db.session() as session:
        await session.execute(
            update(Subscription).values(status="active", current_end=soon, created_at=before)
        )
        organization = await session.get(Organization, owner.org_id)
        organization.plan, organization.paid_seats = Plan.PAID, 5
        await session.commit()
    change = await checkout(client, db, live, 6)
    assert billing.expiries[change] == soon - timedelta(minutes=5)


# --- Deleting an account while something else is going on -----------------------------------


async def test_a_checkout_racing_an_account_deletion_leaves_nothing_at_razorpay(
    app, db, owner, billing, live, run_jobs, client
):
    """Whichever gets there first, no subscription is left that could be paid or
    charged for an account that no longer exists."""
    await go_paid(client, db, live, run_jobs, seats=5)

    async def delete() -> None:
        async with db.session() as session:
            organization = await session.get(Organization, owner.org_id)
            await offboarding.delete_account(session, billing, organization)

    async def start() -> str:
        async with db.session() as session:
            organization = await session.get(Organization, owner.org_id)
            try:
                await billing_service.start_checkout(session, billing, organization, 7)
            except billing_service.OrganizationGone:
                return "refused: the account is gone"
            return "created"

    _, outcome = await asyncio.gather(delete(), start())
    assert outcome in ("refused: the account is gone", "created")
    assert await organisation(db, owner.org_id) is None
    # Everything Razorpay ever held for the account has ended.
    assert {remote.status for remote in billing.subscriptions.values()} == {"cancelled"}


async def test_a_checkout_after_the_account_is_gone_creates_nothing(
    db, owner, billing, live, client
):
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        async with db.session() as other:
            doomed = await other.get(Organization, owner.org_id)
            await offboarding.delete_account(other, billing, doomed)
        with pytest.raises(billing_service.OrganizationGone):
            await billing_service.start_checkout(session, billing, organization, 7)
    assert billing.created == []


# --- Late news does not undo newer news -----------------------------------------------------


async def test_a_late_webhook_does_not_undo_what_razorpay_said_when_asked(
    client, db, owner, billing, headers
):
    sub_id = await checkout(client, db, headers, 7)
    billing.put(
        RemoteSubscription(sub_id, PLAN, "active", 7, RENEWAL - timedelta(days=30), RENEWAL)
    )
    await client.post("/app/billing/refresh", headers=headers)  # asked just now: active
    assert (await row_for(db, sub_id)).status == "active"

    # An event from an hour ago turns up late. It describes an earlier state.
    earlier = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())
    await deliver(client, event_body("subscription.pending", sub_id, "pending", at=earlier))
    assert (await row_for(db, sub_id)).status == "active"

    # An event from after the question is news, and is applied.
    later = int((datetime.now(UTC) + timedelta(minutes=5)).timestamp())
    await deliver(client, event_body("subscription.pending", sub_id, "pending", at=later))
    assert (await row_for(db, sub_id)).status == "pending"


# --- Retry timing ----------------------------------------------------------------------------


def test_no_job_waits_longer_than_an_hour_between_tries():
    """The queue library computes `wait + linear_wait * n + exponential_wait ** (n + 1)`.
    A large `exponential_wait` therefore means hours, then days, between tries."""
    import app.tasks.deploy
    import app.tasks.offboarding  # noqa: F401 - registers its tasks
    from app.tasks import procrastinate_app

    checked = 0
    for name, task in procrastinate_app.tasks.items():
        strategy = task.retry_strategy
        if strategy is None:
            continue
        assert strategy.max_attempts, f"{name} would be retried for ever"
        delays = [
            strategy.wait + strategy.linear_wait * n + strategy.exponential_wait ** (n + 1)
            for n in range(strategy.max_attempts)
        ]
        assert max(delays) <= 3600, (name, delays)
        checked += 1
    assert checked >= 5  # the mailbox jobs and the billing jobs, at least


# --- Cancelling closes everything that is still open at Razorpay ----------------------------


async def test_cancel_closes_a_subscription_that_stopped_after_failed_payments(
    client, db, owner, billing, live, run_jobs
):
    sub_id = await go_paid(client, db, live, run_jobs)
    await deliver(client, event_body("subscription.halted", sub_id, "halted", at=T0 + 50))
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    # It gives no plan, but Razorpay would start it again if a payment went through.
    page = await read(client, "/app/billing")
    assert "stopped after failed payments" in page and "Close it" in page

    response = await client.post("/app/billing/cancel", headers=live)
    assert response.headers["HX-Redirect"] == "/app/billing"
    assert billing.cancellations == [(sub_id, False)]
    assert (await row_for(db, sub_id)).status == "cancelled"
    assert "Close it" not in await read(client, "/app/billing")


async def test_cancel_closes_a_paused_subscription(client, db, owner, billing, live, run_jobs):
    sub_id = await go_paid(client, db, live, run_jobs)
    await deliver(client, event_body("subscription.paused", sub_id, "paused", at=T0 + 50))
    assert "still open at the payment provider" in await read(client, "/app/billing")

    await client.post("/app/billing/cancel", headers=live)
    assert billing.cancellations == [(sub_id, False)]
    assert (await row_for(db, sub_id)).status == "cancelled"


async def test_a_payment_that_was_started_and_not_finished_can_be_cancelled(
    client, db, owner, billing, headers
):
    sub_id = await checkout(client, db, headers, 7)  # the window was opened and left
    page = await read(client, "/app/billing")
    assert "A payment was started and not finished" in page and "Cancel this payment" in page

    response = await client.post("/app/billing/cancel", headers=headers)
    assert response.headers["HX-Redirect"] == "/app/billing"
    assert billing.cancellations == [(sub_id, False)]
    assert (await row_for(db, sub_id)).status == "cancelled"
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    assert "Cancel this payment" not in await read(client, "/app/billing")


async def test_closing_an_open_subscription_reports_a_provider_failure(
    client, db, owner, billing, live, run_jobs
):
    sub_id = await go_paid(client, db, live, run_jobs)
    await deliver(client, event_body("subscription.halted", sub_id, "halted", at=T0 + 50))
    billing.fail_with = BillingUnavailable("down")
    response = await client.post("/app/billing/cancel", headers=live)
    assert 'role="alert"' in response.text
    billing.fail_with = None
    assert (await row_for(db, sub_id)).status == "halted"
    assert "Close it" in await read(client, "/app/billing")  # still offered


# --- Two subscriptions close to a charge are reported loudly --------------------------------


async def test_two_live_subscriptions_near_a_charge_are_reported_as_an_error(
    client, db, owner, billing, live, run_jobs, caplog
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    genuine = billing.cancel_subscription

    async def unreachable(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.cancel_subscription = unreachable
    # The old one could not be retired.
    new = await stray_second_subscription(client, db, billing, run_jobs, owner.org_id, 7)
    billing.put(RemoteSubscription(new, PLAN, "authenticated", 7))

    async with db.session() as session:
        far = RENEWAL - timedelta(days=5)
        near = RENEWAL - timedelta(hours=20)
        assert await billing_service.unsettled(session, owner.org_id)
        assert not await billing_service.double_charge_near(session, owner.org_id, far)
        assert await billing_service.double_charge_near(session, owner.org_id, near)

    # The daily check says so in the log, as an error, while it keeps trying.
    async with db.session() as session:
        await session.execute(
            update(Subscription)
            .where(Subscription.razorpay_subscription_id == old)
            .values(current_end=datetime.now(UTC) + timedelta(hours=20))
        )
        await session.commit()
    billing.put(
        RemoteSubscription(old, PLAN, "active", 5, RENEWAL, datetime.now(UTC) + timedelta(hours=20))
    )
    with caplog.at_level("ERROR", logger="app.tasks.billing"):
        await reconcile_all(db, billing)
    assert "two subscriptions are about to be charged" in caplog.text

    # Once the old one is retired there is nothing to report.
    billing.cancel_subscription = genuine
    caplog.clear()
    with caplog.at_level("ERROR", logger="app.tasks.billing"):
        await reconcile_all(db, billing)
    assert "about to be charged" not in caplog.text
    async with db.session() as session:
        assert not await billing_service.double_charge_near(session, owner.org_id)


# --- An event from the same second as what is already known ---------------------------------


async def _asked_and_active(client, db, billing, headers) -> tuple[str, int]:
    """A subscription Razorpay reported as active when asked. Returns its id and the
    second in which the answer was given."""
    sub_id = await checkout(client, db, headers, 7)
    billing.put(
        RemoteSubscription(sub_id, PLAN, "active", 7, RENEWAL - timedelta(days=30), RENEWAL)
    )
    await client.post("/app/billing/refresh", headers=headers)
    row = await row_for(db, sub_id)
    assert row.status == "active"
    return sub_id, int(row.last_event_at.timestamp())


async def test_a_change_in_the_same_second_as_the_last_answer_is_not_dropped(
    client, db, owner, billing, headers
):
    sub_id, second = await _asked_and_active(client, db, billing, headers)
    # Later in that very second, the charge fails. The event carries the whole second,
    # which is "earlier" than the moment of our question.
    billing.put(
        RemoteSubscription(sub_id, PLAN, "pending", 7, RENEWAL - timedelta(days=30), RENEWAL)
    )
    await deliver(client, event_body("subscription.pending", sub_id, "pending", at=second))
    assert (await row_for(db, sub_id)).status == "pending"


async def test_in_the_same_second_razorpay_is_believed_not_the_event(
    client, db, owner, billing, headers
):
    sub_id, second = await _asked_and_active(client, db, billing, headers)
    # This time the event really is the older one: Razorpay still says active.
    await deliver(client, event_body("subscription.pending", sub_id, "pending", at=second))
    assert (await row_for(db, sub_id)).status == "active"
    # An event from a second before is plainly older, and is ignored without asking.
    await deliver(client, event_body("subscription.halted", sub_id, "halted", at=second - 1))
    assert (await row_for(db, sub_id)).status == "active"


async def test_a_same_second_event_is_kept_until_razorpay_can_be_asked(
    client, db, owner, billing, headers
):
    sub_id, second = await _asked_and_active(client, db, billing, headers)
    billing.put(
        RemoteSubscription(sub_id, PLAN, "pending", 7, RENEWAL - timedelta(days=30), RENEWAL)
    )
    body = event_body("subscription.pending", sub_id, "pending", at=second)
    async with db.session() as session:
        stored = await billing_service.store_event(
            session, billing, body, sign(FAKE_WEBHOOK_SECRET, body), "evt_same_second"
        )
    billing.fail_with = BillingUnavailable("down")
    with pytest.raises(BillingUnavailable):  # the job fails, and the queue tries it again
        await billing_tasks.process_event(db, billing, stored)
    assert (await row_for(db, sub_id)).status == "active"
    async with db.session() as session:
        assert stored in await billing_service.unprocessed_event_ids(
            session, older_than=timedelta(0)
        )

    billing.fail_with = None
    assert await billing_tasks.process_event(db, billing, stored) == "applied"
    assert (await row_for(db, sub_id)).status == "pending"


# --- A subscription is written down before Razorpay is asked for it ------------------------


async def attempts(db: Database) -> list[CheckoutAttempt]:
    """Every checkout attempt on record, oldest first."""
    return await rows(db, CheckoutAttempt, CheckoutAttempt.created_at)


async def age_attempts(db: Database, by: timedelta = timedelta(minutes=2)) -> None:
    """Time passes for the attempts on record."""
    async with db.session() as session:
        await session.execute(
            update(CheckoutAttempt).values(
                created_at=CheckoutAttempt.created_at - by,
                sent_at=CheckoutAttempt.sent_at - by,
                expire_by=CheckoutAttempt.expire_by - by,
                resolved_at=CheckoutAttempt.resolved_at - by,
            )
        )
        await session.commit()


async def subscribe_fails(client: AsyncClient, headers, seats: int = 7) -> str:
    response = await client.post(
        "/app/billing/subscribe", data={"seats": str(seats)}, headers=headers
    )
    assert response.status_code == 200 and 'role="alert"' in response.text, response.text
    return squash(response.text)


async def lose_the_answer(client: AsyncClient, billing, headers, seats: int = 7) -> str:
    """A checkout whose subscription Razorpay creates, without us ever hearing so.
    Returns that subscription's id."""
    before = set(billing.subscriptions)
    billing.lose_answers = True
    await subscribe_fails(client, headers, seats)
    billing.lose_answers = False
    (lost,) = set(billing.subscriptions) - before
    return lost


async def test_a_checkout_is_written_down_and_its_id_goes_with_the_request(
    client, db, owner, billing, headers
):
    sub_id = await checkout(client, db, headers, 7)
    (attempt,) = await attempts(db)
    assert billing.notes[sub_id]["attempt"] == str(attempt.id)
    assert (attempt.seats, attempt.razorpay_subscription_id) == (7, sub_id)
    assert attempt.resolved_at is not None and attempt.stopped_at is None


async def test_a_subscription_whose_answer_was_lost_is_found_and_cancelled_first(
    client, db, owner, billing, headers
):
    """Razorpay creates the subscription and the answer never arrives. We hold no
    row for it. The next checkout must not create a second one beside it."""
    lost = await lose_the_answer(client, billing, headers)
    assert open_at_razorpay(billing) == [lost] and await subscriptions(db) == []
    (attempt,) = await attempts(db)
    assert attempt.resolved_at is None

    new = await checkout(client, db, headers, 7)
    assert open_at_razorpay(billing) == [new]
    assert {row.razorpay_subscription_id: row.status for row in await subscriptions(db)} == {
        lost: "cancelled",
        new: "created",
    }
    first, second = await attempts(db)
    assert first.razorpay_subscription_id == lost and second.razorpay_subscription_id == new
    assert first.resolved_at is not None and second.resolved_at is not None


async def test_the_same_when_the_answer_arrived_and_could_not_be_saved(
    client, db, owner, billing, headers, monkeypatch
):
    """Razorpay answers, and the commit that would save the answer fails."""
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        genuine = session.commit

        async def commit():
            if billing.created:  # Razorpay has answered: this commit saves the answer
                raise RuntimeError("the connection to the database was lost")
            await genuine()

        session.commit = commit
        with pytest.raises(RuntimeError):
            await billing_service.start_checkout(session, billing, organization, 7)
    (lost,) = open_at_razorpay(billing)
    assert await subscriptions(db) == []
    (attempt,) = await attempts(db)
    assert attempt.sent_at is not None and attempt.resolved_at is None

    new = await checkout(client, db, headers, 7)
    assert open_at_razorpay(billing) == [new] and (await row_for(db, lost)).status == "cancelled"


async def test_nothing_is_created_while_an_earlier_attempt_cannot_be_checked(
    client, db, owner, billing, headers
):
    lost = await lose_the_answer(client, billing, headers)
    genuine = billing.find_subscription

    async def unreachable(attempt, since):
        raise BillingUnavailable("down")

    billing.find_subscription = unreachable
    assert "could not be reached" in await subscribe_fails(client, headers)
    assert len(billing.created) == 1 and open_at_razorpay(billing) == [lost]

    billing.find_subscription = genuine
    new = await checkout(client, db, headers, 7)
    assert open_at_razorpay(billing) == [new]


async def test_an_attempt_that_left_nothing_behind_holds_the_next_one_up_for_a_minute(
    client, db, owner, billing, headers
):
    """Razorpay could not be reached. Whether it created anything cannot be known
    at once: a request that timed out here may still be carried out there."""
    genuine = billing.create_subscription

    async def unreachable(**options):
        raise BillingUnavailable("down")

    billing.create_subscription = unreachable
    await subscribe_fails(client, headers)
    billing.create_subscription = genuine

    assert "Try again in a minute" in await subscribe_fails(client, headers)
    assert billing.created == [] and len(await attempts(db)) == 1

    await age_attempts(db)
    new = await checkout(client, db, headers, 7)
    assert open_at_razorpay(billing) == [new]
    # The first attempt is not written off: it is asked about again later.
    first = (await attempts(db))[0]
    assert first.sent_at is not None and first.resolved_at is None


async def test_a_refusal_from_razorpay_leaves_nothing_in_doubt(client, db, owner, billing, headers):
    genuine = billing.create_subscription

    async def refused(**options):
        raise BillingRefused("the plan does not exist")

    billing.create_subscription = refused
    assert "The payment provider refused" in await subscribe_fails(client, headers)
    (attempt,) = await attempts(db)
    assert attempt.resolved_at is not None and attempt.razorpay_subscription_id is None

    billing.create_subscription = genuine
    await checkout(client, db, headers, 7)  # at once: there is nothing to wait for


async def test_a_request_that_is_refused_before_razorpay_is_asked_leaves_no_open_attempt(
    client, db, owner, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    billing.fail_with = BillingRefused("not now")  # the running one cannot be cancelled
    await subscribe_fails(client, live, 7)
    billing.fail_with = None
    assert all(attempt.resolved_at is not None for attempt in await attempts(db))
    assert open_at_razorpay(billing) == [old]


async def test_the_daily_check_finds_a_subscription_nobody_recorded(
    client, db, owner, billing, headers
):
    lost = await lose_the_answer(client, billing, headers)
    await reconcile_all(db, billing)
    assert open_at_razorpay(billing) == []
    (row,) = await subscriptions(db)
    assert (row.razorpay_subscription_id, row.status, row.quantity) == (lost, "cancelled", 7)
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE
    assert all(attempt.resolved_at is not None for attempt in await attempts(db))
    async with db.session() as session:
        assert await billing_service.organisations_to_reconcile(session) == []


async def test_cancel_closes_a_subscription_nobody_recorded(client, db, owner, billing, headers):
    lost = await lose_the_answer(client, billing, headers)
    response = await client.post("/app/billing/cancel", headers=headers)
    assert response.headers["HX-Redirect"] == "/app/billing"
    assert open_at_razorpay(billing) == [] and (await row_for(db, lost)).status == "cancelled"


async def test_deleting_the_account_closes_a_subscription_nobody_recorded(
    client, db, owner, billing, headers
):
    await lose_the_answer(client, billing, headers)
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        await offboarding.delete_account(session, billing, organization)
    assert open_at_razorpay(billing) == []
    assert await organisation(db, owner.org_id) is None


async def test_a_payment_for_a_subscription_nobody_recorded_is_honoured(
    client, db, owner, billing, headers, run_jobs
):
    """Nobody is ever shown the payment window of such a subscription. But if
    Razorpay reports it as paid all the same, the customer gets what they paid
    for, and the subscription is on record from then on."""
    lost = await lose_the_answer(client, billing, headers)
    (attempt,) = await attempts(db)
    notes = {"org_id": str(owner.org_id), "attempt": str(attempt.id)}
    body = event_body("subscription.activated", lost, "active", notes=notes)
    assert (await deliver(client, body)).json() == {"status": "queued"}
    await run_jobs()

    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)
    (row,) = await subscriptions(db)
    assert (row.razorpay_subscription_id, row.status) == (lost, "active")
    assert (await attempts(db))[0].resolved_at is not None


async def test_an_event_naming_an_attempt_we_do_not_have_is_still_not_ours(
    client, db, owner, headers
):
    notes = {"org_id": str(owner.org_id), "attempt": "5f0c1a52-6d1e-4c0e-9a39-0d8a7e1b2c3d"}
    body = event_body("subscription.activated", "sub_elsewhere", "active", notes=notes)
    assert (await deliver(client, body)).json() == {"status": "queued"}
    assert await subscriptions(db) == []
    assert (await organisation(db, owner.org_id)).plan == Plan.FREE


async def test_cancel_stops_a_checkout_that_has_not_asked_razorpay_yet(
    client, db, owner, billing, live, run_jobs, monkeypatch
):
    """The admin continues to payment for a change of seats. The running
    subscription is cancelled and that is saved, which lets go of the lock. Before
    the checkout has it back, "Cancel" runs from start to finish in another tab.
    The checkout must not go on to create a subscription after that."""
    old = await go_paid(client, db, live, run_jobs, seats=5)
    genuine = billing_service._lock
    taken = 0
    cancel_returned: list[bool] = []

    async def lock(session, org_id):
        nonlocal taken
        taken += 1
        if taken == 2:  # the checkout, coming back for the lock
            monkeypatch.setattr(billing_service, "_lock", genuine)
            async with db.session() as other:
                organization = await other.get(Organization, owner.org_id)
                cancel_returned.append(await billing_service.cancel(other, billing, organization))
        await genuine(session, org_id)

    monkeypatch.setattr(billing_service, "_lock", lock)
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        with pytest.raises(billing_service.SeatsRefused, match="cancelled before it started"):
            await billing_service.start_checkout(session, billing, organization, 7)

    assert cancel_returned == [False]  # it found the checkout, and reported no error
    assert len(billing.created) == 1 and open_at_razorpay(billing) == []
    row = await row_for(db, old)
    assert (row.status, row.paid_through) == ("cancelled", RENEWAL)
    stopped = (await attempts(db))[-1]
    assert stopped.stopped_at is not None and stopped.resolved_at is not None
    assert stopped.razorpay_subscription_id is None
    # Nothing is left in the way of buying again.
    new = await change_seats(client, db, live, run_jobs, 7)
    assert open_at_razorpay(billing) == [new]


async def test_cancel_during_a_first_purchase_stops_it_too(
    client, db, owner, billing, headers, monkeypatch
):
    genuine = billing_service._lock
    taken = 0

    async def lock(session, org_id):
        nonlocal taken
        taken += 1
        if taken == 2:
            monkeypatch.setattr(billing_service, "_lock", genuine)
            response = await client.post("/app/billing/cancel", headers=headers)
            assert response.headers["HX-Redirect"] == "/app/billing"
        await genuine(session, org_id)

    monkeypatch.setattr(billing_service, "_lock", lock)
    assert "cancelled before it started" in await subscribe_fails(client, headers)
    assert billing.created == [] and await subscriptions(db) == []


async def test_razorpay_find_looks_through_the_subscriptions_created_since(razorpay_gateway):
    since = datetime.fromtimestamp(T0, tz=UTC)
    recorder = _Recorder(
        {
            "entity": "collection",
            "count": 2,
            "items": [
                {"id": "sub_1", "status": "created", "plan_id": "plan_x", "notes": []},
                {
                    "id": "sub_2",
                    "status": "created",
                    "plan_id": "plan_x",
                    "quantity": 4,
                    "notes": {"org_id": "o1", "attempt": "a-2"},
                },
            ],
        }
    )
    razorpay_gateway._client.subscription = recorder
    found = await razorpay_gateway.find_subscription("a-2", since)
    assert (found.id, found.status, found.quantity) == ("sub_2", "created", 4)
    assert await razorpay_gateway.find_subscription("a-9", since) is None
    name, args, kwargs = recorder.calls[0]
    assert name == "all" and kwargs == {"timeout": 20}
    assert args == ({"from": T0 - 600, "to": T0 + 3600, "count": 100, "skip": 0},)


async def test_razorpay_find_never_says_not_there_without_having_read_them_all(razorpay_gateway):
    since = datetime.fromtimestamp(T0, tz=UTC)
    page = [{"id": f"sub_{n}", "status": "created", "plan_id": "plan_x"} for n in range(100)]
    recorder = _Recorder({"items": page})
    razorpay_gateway._client.subscription = recorder
    with pytest.raises(BillingUnavailable):  # every page is full: there may be more
        await razorpay_gateway.find_subscription("a-2", since)
    assert [args[0]["skip"] for _, args, _ in recorder.calls][:3] == [0, 100, 200]

    razorpay_gateway._client.subscription = _Recorder({"error": "html page"})
    with pytest.raises(BillingUnavailable):
        await razorpay_gateway.find_subscription("a-2", since)


# --- "Razorpay shows nothing" is not proof, and an open attempt outlives its account --------


async def test_that_razorpay_is_being_asked_is_on_record_before_it_is_asked(
    client, db, owner, billing, headers
):
    genuine = billing.create_subscription
    on_record: list[CheckoutAttempt] = []

    async def create(**options):
        on_record.extend(await attempts(db))  # another connection: only what is saved
        return await genuine(**options)

    billing.create_subscription = create
    sub_id = await checkout(client, db, headers, 7)
    (attempt,) = on_record
    assert attempt.sent_at is not None and attempt.resolved_at is None
    # Until when it can be approved, exactly as Razorpay was told.
    assert attempt.expire_by == billing.expiries[sub_id]


async def test_a_subscription_that_shows_up_late_is_still_found_and_cancelled(
    client, db, owner, billing, headers
):
    """The answer is lost, and for a while Razorpay's list does not show the
    subscription either. After a minute the admin may try again. The first attempt
    is not written off for that: it is asked about until the subscription turns up."""
    lost = await lose_the_answer(client, billing, headers)
    genuine = billing.find_subscription

    async def not_listed_yet(attempt, since):
        return None

    billing.find_subscription = not_listed_yet
    assert "Try again in a minute" in await subscribe_fails(client, headers)
    await age_attempts(db)
    new = await checkout(client, db, headers, 7)
    first = (await attempts(db))[0]
    assert first.resolved_at is None and first.sent_at is not None
    assert sorted(open_at_razorpay(billing)) == sorted([lost, new])
    assert await billing_tasks.settle_open_attempts(db, billing) == 1  # still not listed
    assert (await attempts(db))[0].resolved_at is None

    billing.find_subscription = genuine  # the list has caught up
    assert await billing_tasks.settle_open_attempts(db, billing) == 1
    assert open_at_razorpay(billing) == [new]
    assert (await row_for(db, lost)).status == "cancelled"
    assert (await row_for(db, new)).status == "created"
    assert all(attempt.resolved_at is not None for attempt in await attempts(db))
    assert await billing_tasks.settle_open_attempts(db, billing) == 0


async def test_an_attempt_is_closed_only_when_nothing_could_be_approved_any_more(
    client, db, owner, billing, headers
):
    genuine = billing.create_subscription

    async def unreachable(**options):
        raise BillingUnavailable("down")

    billing.create_subscription = unreachable
    await subscribe_fails(client, headers)
    billing.create_subscription = genuine

    # Five minutes after the last moment it could have been approved: not yet.
    await age_attempts(db, timedelta(minutes=65))
    assert await billing_tasks.settle_open_attempts(db, billing) == 1
    assert (await attempts(db))[0].resolved_at is None
    # Well after it.
    await age_attempts(db, timedelta(minutes=10))
    await billing_tasks.settle_open_attempts(db, billing)
    (attempt,) = await attempts(db)
    assert attempt.resolved_at is not None and attempt.razorpay_subscription_id is None
    async with db.session() as session:
        assert await billing_service.open_attempt_orgs(session) == []


async def test_an_attempt_that_never_reached_razorpay_holds_nothing_up(
    client, db, owner, billing, headers
):
    """Its checkout stopped (the server was restarted, say) after writing the
    attempt down and before asking Razorpay. Nothing can exist for it."""
    async with db.session() as session:
        session.add(CheckoutAttempt(org_id=owner.org_id, seats=7))
        await session.commit()
    # The worker leaves a fresh one alone: its checkout may be about to ask.
    await billing_tasks.settle_open_attempts(db, billing)
    assert (await attempts(db))[0].resolved_at is None

    await checkout(client, db, headers, 7)  # at once, without asking Razorpay about it
    first = (await attempts(db))[0]
    assert first.resolved_at is not None and first.stopped_at is not None

    async with db.session() as session:
        session.add(CheckoutAttempt(org_id=owner.org_id, seats=7))
        await session.commit()
    await age_attempts(db)
    await billing_tasks.settle_open_attempts(db, billing)  # a minute old: the worker closes it
    assert all(attempt.resolved_at is not None for attempt in await attempts(db))


async def delete_the_account(db: Database, billing, org_id) -> None:
    async with db.session() as session:
        await offboarding.delete_account(session, billing, await session.get(Organization, org_id))
    assert await organisation(db, org_id) is None


async def test_deleting_the_account_keeps_an_attempt_razorpay_cannot_be_asked_about(
    client, db, owner, billing, headers
):
    """The record a stray subscription can be found by must not go with the account."""
    lost = await lose_the_answer(client, billing, headers)
    genuine = billing.find_subscription

    async def unreachable(attempt, since):
        raise BillingUnavailable("down")

    billing.find_subscription = unreachable
    await delete_the_account(db, billing, owner.org_id)
    (attempt,) = await attempts(db)
    assert attempt.org_id is None and attempt.resolved_at is None
    assert open_at_razorpay(billing) == [lost]

    await billing_tasks.settle_open_attempts(db, billing)  # still unreachable: kept
    assert len(await attempts(db)) == 1

    billing.find_subscription = genuine
    await billing_tasks.settle_open_attempts(db, billing)
    assert open_at_razorpay(billing) == [] and await attempts(db) == []


async def test_an_attempt_of_a_deleted_account_goes_once_nothing_can_come_of_it(
    client, db, owner, billing, headers
):
    await checkout(client, db, headers, 5)  # an ordinary one, answered: goes with the account
    genuine = billing.create_subscription

    async def unreachable(**options):
        raise BillingUnavailable("down")

    billing.create_subscription = unreachable
    await age_attempts(db)
    await subscribe_fails(client, headers)
    billing.create_subscription = genuine

    await delete_the_account(db, billing, owner.org_id)
    (attempt,) = await attempts(db)
    assert attempt.org_id is None and attempt.sent_at is not None
    await billing_tasks.settle_open_attempts(db, billing)
    assert len(await attempts(db)) == 1  # it could still be approved
    await age_attempts(db, timedelta(minutes=75))
    await billing_tasks.settle_open_attempts(db, billing)
    # Closed, and kept a while longer in case an event about it still arrives.
    (attempt,) = await attempts(db)
    assert attempt.resolved_at is not None
    await age_attempts(db, timedelta(days=3, minutes=1))
    await billing_tasks.settle_open_attempts(db, billing)
    assert await attempts(db) == []


async def test_an_event_for_a_deleted_accounts_subscription_changes_nothing(
    client, db, owner, billing, headers, make_owner
):
    lost = await lose_the_answer(client, billing, headers)
    genuine = billing.find_subscription

    async def unreachable(attempt, since):
        raise BillingUnavailable("down")

    billing.find_subscription = unreachable
    await delete_the_account(db, billing, owner.org_id)
    billing.find_subscription = genuine
    (attempt,) = await attempts(db)
    body = event_body("subscription.activated", lost, "active", notes={"attempt": str(attempt.id)})
    assert (await deliver(client, body)).json() == {"status": "queued"}
    assert await subscriptions(db) == []
    # The worker cancels it, paid or not: there is no account left for it.
    billing.put(RemoteSubscription(lost, PLAN, "active", 7))
    await billing_tasks.settle_open_attempts(db, billing)
    assert open_at_razorpay(billing) == [] and await attempts(db) == []


# --- A subscription that is known is cancelled by its id, until Razorpay confirms -----------


async def test_a_found_subscription_that_cannot_be_cancelled_yet_is_not_forgotten(
    client, db, owner, billing, headers
):
    """The worker finds the lost subscription, and Razorpay then fails to cancel
    it. The attempt must stay in the worker's round until the cancellation is
    confirmed, and from then on the list is not needed to find it."""
    lost = await lose_the_answer(client, billing, headers)
    cancel, find = billing.cancel_subscription, billing.find_subscription

    async def cannot_cancel(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.cancel_subscription = cannot_cancel
    assert await billing_tasks.settle_open_attempts(db, billing) == 1
    (attempt,) = await attempts(db)
    assert attempt.razorpay_subscription_id == lost and attempt.resolved_at is None
    assert (await row_for(db, lost)).status == "created" and open_at_razorpay(billing) == [lost]
    # A checkout meanwhile creates nothing beside it.
    assert "could not be reached" in await subscribe_fails(client, headers)
    assert len(billing.created) == 1
    assert await billing_tasks.settle_open_attempts(db, billing) == 1  # still in the round

    async def no_listing(attempt, since):
        raise BillingUnavailable("the listing is down")

    billing.cancel_subscription, billing.find_subscription = cancel, no_listing
    assert await billing_tasks.settle_open_attempts(db, billing) == 1
    assert open_at_razorpay(billing) == [] and (await row_for(db, lost)).status == "cancelled"
    assert (await attempts(db))[0].resolved_at is not None
    billing.find_subscription = find
    assert await billing_tasks.settle_open_attempts(db, billing) == 0


async def test_what_a_failed_checkout_found_out_is_kept(client, db, owner, billing, headers):
    lost = await lose_the_answer(client, billing, headers)
    cancel = billing.cancel_subscription

    async def cannot_cancel(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.cancel_subscription = cannot_cancel
    await subscribe_fails(client, headers)
    billing.cancel_subscription = cancel
    (attempt,) = await attempts(db)
    assert attempt.razorpay_subscription_id == lost and attempt.resolved_at is None
    assert (await row_for(db, lost)).status == "created"


async def test_a_deleted_accounts_subscription_named_by_an_event_is_cancelled_by_its_id(
    client, db, owner, billing, headers
):
    """The account is deleted while Razorpay's list does not show the lost
    subscription. A signed event then names it. The list never catches up, and the
    time to approve it runs out. The record must not be dropped for that: the
    subscription is known, and is cancelled by its id."""
    lost = await lose_the_answer(client, billing, headers)
    cancel = billing.cancel_subscription

    async def not_listed(attempt, since):
        return None

    billing.find_subscription = not_listed
    await delete_the_account(db, billing, owner.org_id)
    (attempt,) = await attempts(db)
    assert attempt.org_id is None and attempt.razorpay_subscription_id is None

    body = event_body("subscription.activated", lost, "active", notes={"attempt": str(attempt.id)})
    assert (await deliver(client, body)).json() == {"status": "queued"}
    billing.put(RemoteSubscription(lost, PLAN, "active", 7))
    (attempt,) = await attempts(db)
    assert attempt.razorpay_subscription_id == lost and attempt.resolved_at is None

    # Long after it could last have been approved, with Razorpay refusing to cancel.
    async def cannot_cancel(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.cancel_subscription = cannot_cancel
    await age_attempts(db, timedelta(hours=3))
    await billing_tasks.settle_open_attempts(db, billing)
    assert len(await attempts(db)) == 1 and open_at_razorpay(billing) == [lost]

    billing.cancel_subscription = cancel
    await billing_tasks.settle_open_attempts(db, billing)
    assert open_at_razorpay(billing) == [] and await attempts(db) == []


async def test_a_deleted_accounts_subscription_found_in_the_list_is_kept_until_it_has_ended(
    client, db, owner, billing, headers
):
    lost = await lose_the_answer(client, billing, headers)
    cancel, find = billing.cancel_subscription, billing.find_subscription

    async def unreachable(attempt, since):
        raise BillingUnavailable("down")

    async def cannot_cancel(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.find_subscription = unreachable
    await delete_the_account(db, billing, owner.org_id)
    billing.find_subscription, billing.cancel_subscription = find, cannot_cancel
    await billing_tasks.settle_open_attempts(db, billing)  # found; not cancelled
    (attempt,) = await attempts(db)
    assert attempt.razorpay_subscription_id == lost

    billing.find_subscription = unreachable  # from here on the id is enough
    await age_attempts(db, timedelta(hours=3))
    await billing_tasks.settle_open_attempts(db, billing)
    assert len(await attempts(db)) == 1
    billing.cancel_subscription = cancel
    await billing_tasks.settle_open_attempts(db, billing)
    assert open_at_razorpay(billing) == [] and await attempts(db) == []


# --- Saving "Razorpay is being asked" does not depend on the request's own pool -------------


def database_with_a_pool_of(db: Database, size: int) -> Database:
    url = db.engine.url.render_as_string(hide_password=False)
    return Database(url, pool_size=size, max_overflow=0, pool_timeout=2)


async def test_checkout_gets_through_when_its_pool_has_no_connection_to_spare(db, owner, billing):
    tight = database_with_a_pool_of(db, 1)
    try:
        async with tight.session() as session:  # this request holds the only connection
            organization = await session.get(Organization, owner.org_id)
            subscription, _ = await asyncio.wait_for(
                billing_service.start_checkout(session, billing, organization, 7), timeout=30
            )
    finally:
        await tight.dispose()
    (attempt,) = await attempts(db)
    assert attempt.sent_at is not None
    assert attempt.razorpay_subscription_id == subscription.razorpay_subscription_id


async def test_checkouts_that_fill_the_pool_all_get_through(db, owner, billing, make_owner):
    """As many checkouts at once as the pool has connections, each for another
    organisation, so each holds a connection and its own billing lock when it
    comes to saving that Razorpay is being asked. None may wait for another."""
    org_ids = [owner.org_id] + [(await make_owner(f"admin@pool{n}.test")).org_id for n in range(5)]
    tight = database_with_a_pool_of(db, len(org_ids))

    async def start(org_id) -> str:
        async with tight.session() as session:
            organization = await session.get(Organization, org_id)
            subscription, _ = await billing_service.start_checkout(
                session, billing, organization, 6
            )
            return subscription.razorpay_subscription_id

    try:
        created = await asyncio.wait_for(
            asyncio.gather(*(start(org_id) for org_id in org_ids)), timeout=60
        )
    finally:
        await tight.dispose()
    assert sorted(created) == sorted(open_at_razorpay(billing)) and len(created) == len(org_ids)
    assert all(attempt.resolved_at is not None for attempt in await attempts(db))


# --- The cleanup for deleted accounts and an event about the same subscription --------------


async def a_deleted_account_with_a_lost_subscription(client, db, owner, billing, headers):
    """The answer is lost, Razorpay's list never shows the subscription, and the
    account is deleted. Returns (the subscription's id, an event that names it)."""
    lost = await lose_the_answer(client, billing, headers)

    async def not_listed(attempt, since):
        return None

    billing.find_subscription = not_listed
    await delete_the_account(db, billing, owner.org_id)
    (attempt,) = await attempts(db)
    body = event_body("subscription.activated", lost, "active", notes={"attempt": str(attempt.id)})
    return lost, body


async def test_an_event_saved_while_the_cleanup_is_asking_razorpay_is_not_lost(
    client, db, owner, billing, headers
):
    """The time to approve the subscription is over, and the cleanup asks Razorpay
    one last time. While it waits for the answer ("nothing"), a signed event that
    names the subscription is saved. The cleanup read the attempt before that; it
    must not close or drop it on the strength of what it read."""
    lost, body = await a_deleted_account_with_a_lost_subscription(
        client, db, owner, billing, headers
    )
    await age_attempts(db, timedelta(hours=3))
    not_listed = billing.find_subscription

    async def the_event_arrives_meanwhile(attempt, since):
        assert (await deliver(client, body)).json() == {"status": "queued"}
        return None

    billing.find_subscription = the_event_arrives_meanwhile
    billing.put(RemoteSubscription(lost, PLAN, "active", 7))
    await billing_tasks.settle_open_attempts(db, billing)
    (attempt,) = await attempts(db)
    assert attempt.razorpay_subscription_id == lost and attempt.resolved_at is None
    assert open_at_razorpay(billing) == [lost]

    billing.find_subscription = not_listed
    await billing_tasks.settle_open_attempts(db, billing)  # by its id
    assert open_at_razorpay(billing) == [] and await attempts(db) == []


async def test_an_event_that_arrives_after_the_time_ran_out_still_finds_the_record(
    client, db, owner, billing, headers
):
    lost, body = await a_deleted_account_with_a_lost_subscription(
        client, db, owner, billing, headers
    )
    await age_attempts(db, timedelta(hours=3))
    await billing_tasks.settle_open_attempts(db, billing)
    (attempt,) = await attempts(db)  # closed, and kept
    assert attempt.resolved_at is not None and attempt.razorpay_subscription_id is None

    await age_attempts(db, timedelta(days=1))  # Razorpay retries a webhook for a day
    assert (await deliver(client, body)).json() == {"status": "queued"}
    billing.put(RemoteSubscription(lost, PLAN, "active", 7))
    (attempt,) = await attempts(db)
    assert attempt.razorpay_subscription_id == lost and attempt.resolved_at is None
    await billing_tasks.settle_open_attempts(db, billing)
    assert open_at_razorpay(billing) == [] and await attempts(db) == []


async def test_a_closed_record_goes_after_three_days_and_a_known_subscription_never_does(
    db, billing
):
    long_ago = datetime.now(UTC) - timedelta(days=4)
    billing.put(RemoteSubscription("sub_known", PLAN, "active", 1))
    async with db.session() as session:
        for known in (None, "sub_known"):
            session.add(
                CheckoutAttempt(
                    seats=1,
                    created_at=long_ago,
                    sent_at=long_ago,
                    expire_by=long_ago,
                    resolved_at=long_ago,
                    razorpay_subscription_id=known,
                )
            )
        await session.commit()
    cancel = billing.cancel_subscription

    async def cannot_cancel(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.cancel_subscription = cannot_cancel
    await billing_tasks.settle_open_attempts(db, billing)
    assert [attempt.razorpay_subscription_id for attempt in await attempts(db)] == ["sub_known"]

    billing.cancel_subscription = cancel
    await billing_tasks.settle_open_attempts(db, billing)
    assert open_at_razorpay(billing) == [] and await attempts(db) == []


async def test_cancelling_a_recovered_paid_subscription_keeps_the_time_paid_for(
    client, db, owner, billing, headers
):
    """A lost subscription that turns out to be paid is found in Razorpay's list at
    the moment the admin cancels. It is cancelled in the same request, and the
    cycle that was paid for must still count."""
    lost = await lose_the_answer(client, billing, headers)
    billing.put(RemoteSubscription(lost, PLAN, "active", 7, RENEWAL - timedelta(days=30), RENEWAL))
    response = await client.post("/app/billing/cancel", headers=headers)
    assert response.headers["HX-Redirect"] == "/app/billing"

    row = await row_for(db, lost)
    assert (row.status, row.current_end, row.paid_through) == ("cancelled", RENEWAL, RENEWAL)
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)
    assert open_at_razorpay(billing) == []
    page = await read(client, "/app/billing")
    assert "Your paid plan is cancelled" in page and RENEWAL_TEXT in page


async def test_an_event_accepted_and_not_yet_applied_keeps_the_record_past_its_time(
    client, db, owner, billing, headers
):
    """Razorpay was told the event arrived, so it will not send it again. If the
    worker only gets to it after the record's three days are up, the record must
    still be there for it."""
    lost, body = await a_deleted_account_with_a_lost_subscription(
        client, db, owner, billing, headers
    )
    await age_attempts(db, timedelta(hours=3))
    await billing_tasks.settle_open_attempts(db, billing)  # closed, and kept
    await age_attempts(db, timedelta(days=4))  # past the three days

    # Stored by the webhook, and not applied: the worker is behind.
    async with db.session() as session:
        stored = await billing_service.store_event(
            session, billing, body, sign(FAKE_WEBHOOK_SECRET, body), "evt_waiting"
        )
    # An event about some other attempt is waiting too. It keeps nothing.
    other = event_body(
        "subscription.activated",
        "sub_other",
        "active",
        notes={"attempt": "5f0c1a52-6d1e-4c0e-9a39-0d8a7e1b2c3d"},
    )
    async with db.session() as session:
        await billing_service.store_event(
            session, billing, other, sign(FAKE_WEBHOOK_SECRET, other), "evt_other"
        )
        session.add(
            CheckoutAttempt(
                seats=1,
                sent_at=datetime.now(UTC) - timedelta(days=5),
                expire_by=datetime.now(UTC) - timedelta(days=5),
                resolved_at=datetime.now(UTC) - timedelta(days=4),
            )
        )
        await session.commit()

    await billing_tasks.settle_open_attempts(db, billing)
    (attempt,) = await attempts(db)  # the one the waiting event names; the other is gone
    assert attempt.razorpay_subscription_id is None and attempt.resolved_at is not None

    # The worker gets to the event at last.
    assert await billing_tasks.process_event(db, billing, stored) == "ignored"
    billing.put(RemoteSubscription(lost, PLAN, "active", 7))
    (attempt,) = await attempts(db)
    assert attempt.razorpay_subscription_id == lost and attempt.resolved_at is None
    await billing_tasks.settle_open_attempts(db, billing)
    assert open_at_razorpay(billing) == [] and await attempts(db) == []
