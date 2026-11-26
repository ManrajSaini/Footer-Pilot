"""Plans and billing: the free limit, buying and changing seats, Razorpay's webhook, cancelling.

Razorpay is never contacted. The app runs with its fake gateway, and webhook requests
are built and signed here the way Razorpay signs them.
"""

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
    Deployment,
    DeploymentTrigger,
    Employee,
    Organization,
    Plan,
    Subscription,
)
from app.services import billing as billing_service
from app.services import plans
from app.services.sync import sync_org
from app.tasks.billing import reconcile_all
from app.tasks.sync import request_sync
from tests.fakes import ScriptedDirectory, ScriptedGmail, gateways, person
from tests.helpers import HTMX, form, sign_in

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
    return await client.post(WEBHOOK, content=body, headers=request_headers)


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
    assert (await deliver(client, body)).json() == {"status": "applied"}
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


async def test_an_earlier_unpaid_attempt_is_dropped(client, db, owner, billing, headers):
    first = await checkout(client, db, headers, 7)
    second = await checkout(client, db, headers, 9)
    assert second != first
    (row,) = await subscriptions(db)
    assert (row.razorpay_subscription_id, row.quantity) == (second, 9)
    assert billing.cancellations == [(first, False)]


@pytest.mark.parametrize(
    ("seats", "message"),
    [
        ("", "whole number"),
        ("abc", "whole number"),
        ("1.5", "whole number"),
        ("-3", "whole number"),
        ("٣", "whole number"),
        ("0", "between 1 and 100,000"),
        ("100001", "between 1 and 100,000"),
        ("99999999999999999999", "between 1 and 100,000"),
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

    response = await client.post("/app/billing/subscribe", data={"seats": "3"}, headers=headers)
    options = json.loads(response.headers["HX-Trigger-After-Settle"])["open-checkout"]
    (row,) = await subscriptions(db)
    assert options["subscription_id"] == row.razorpay_subscription_id
    assert options["key"] == "rzp_fake_key"
    assert options["prefill"]["email"] == "admin@acme.test"
    assert "readonly" not in options  # the admin may enter another email and a phone
    assert "3 employees" in options["description"]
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


async def test_adding_seats_charges_a_full_month_for_them_and_covers_them_at_once(
    client, db, owner, mail, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    mail.writes.clear()

    response = await client.post("/app/billing/quote", data={"seats": "7"}, headers=live)
    text = squash(response.text)
    assert "From 5 to 7 seats." in text
    # Two extra seats, a full month each, whatever day of the cycle it is.
    assert "Today: ₹198" in text and "for the 2 extra seats, at ₹99 each" in text
    assert "full month's price however many days are left" in text
    assert f"From {RENEWAL_TEXT}: ₹693 per month" in text

    response = await client.post("/app/billing/subscribe", data={"seats": "7"}, headers=live)
    assert "Simulated checkout" in response.text and "₹198" in response.text
    _, new_row = await subscriptions(db)
    new = new_row.razorpay_subscription_id
    # The new subscription starts billing exactly when the running one's cycle ends.
    assert billing.created[-1] == Created(new, 7, RENEWAL, 19800, "2 extra seats until renewal")
    assert (new_row.status, new_row.starts_at, new_row.upfront_amount) == (
        "created",
        RENEWAL,
        19800,
    )
    # Until the payment goes through, nothing changes.
    assert (await organisation(db, owner.org_id)).paid_seats == 5
    assert billing.cancellations == []

    await change_seats(client, db, live, run_jobs, 7)  # drops that attempt and pays a new one
    old_row, new_row = await subscriptions(db)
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
    assert "You cancelled the paid plan" not in page

    # The renewal: one subscription, seven seats, one charge a month from here on.
    await end_cycle(client, db, billing, run_jobs, new, 7)
    old_row, new_row = await subscriptions(db)
    assert (old_row.status, old_row.paid_through, new_row.status) == ("cancelled", None, "active")
    organization = await organisation(db, owner.org_id)
    assert (organization.plan, organization.paid_seats) == (Plan.PAID, 7)
    page = await read(client, "/app/billing")
    assert "7 seats at ₹99 each" in page and "Your change is in place" not in page


async def test_a_hundred_extra_seats_are_never_free(client, db, owner, billing, live, run_jobs):
    await go_paid(client, db, live, run_jobs, seats=7)
    response = await client.post("/app/billing/quote", data={"seats": "107"}, headers=live)
    text = squash(response.text)
    assert "Today: ₹9,900" in text and "for the 100 extra seats" in text
    assert f"From {RENEWAL_TEXT}: ₹10,593 per month" in text

    await checkout(client, db, live, 107)
    assert billing.created[-1].upfront_amount == 100 * 9900
    # Not paid: the hundred are not covered.
    assert (await organisation(db, owner.org_id)).paid_seats == 7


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


async def test_a_second_change_replaces_the_first(client, db, owner, billing, live, run_jobs):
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


async def test_a_change_that_is_never_paid_changes_nothing(
    client, db, owner, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    await checkout(client, db, live, 9)  # the payment window is closed without paying

    assert (await organisation(db, owner.org_id)).paid_seats == 5
    assert billing.cancellations == []
    page = await read(client, "/app/billing")
    assert "Your change is in place" not in page and "5 seats at ₹99 each" in page
    assert (await row_for(db, old)).status == "active"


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


async def test_retiring_the_old_subscription_is_retried_by_the_daily_check(
    client, db, owner, billing, live, run_jobs
):
    old = await go_paid(client, db, live, run_jobs, seats=5)
    genuine = billing.cancel_subscription

    async def unreachable(subscription_id, *, at_cycle_end):
        raise BillingUnavailable("down")

    billing.cancel_subscription = unreachable
    new = await change_seats(client, db, live, run_jobs, 7)
    # The seats are paid for and covered even though the old one could not be stopped.
    assert (await organisation(db, owner.org_id)).paid_seats == 7
    assert (await row_for(db, old)).status == "active"

    billing.cancel_subscription = genuine
    billing.put(RemoteSubscription(old, PLAN, "active", 5, RENEWAL, RENEWAL))
    billing.put(RemoteSubscription(new, PLAN, "authenticated", 7))
    assert await reconcile_all(db, billing) == {"unchanged": 1}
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
    third = await change_seats(client, db, live, run_jobs, 4, at=T0 + 2000)
    assert await alive() == [third]
    await end_cycle(client, db, billing, run_jobs, third, 4)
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
    assert response.status_code == 200 and response.json() == {"status": "applied"}
    assert "set-cookie" not in response.headers


async def test_a_replayed_event_is_processed_once(client, db, owner, mail, live, run_jobs):
    sub_id = await checkout(client, db, live)
    body = event_body("subscription.activated", sub_id, "active")

    first = await deliver(client, body, event_id="evt_same")
    again = await deliver(client, body, event_id="evt_same")
    assert (first.json(), again.json()) == ({"status": "applied"}, {"status": "duplicate"})
    assert again.status_code == 200  # a 2xx stops Razorpay retrying

    (event,) = await rows(db, BillingEvent)
    assert (event.razorpay_event_id, event.event_type) == ("evt_same", "subscription.activated")
    assert event.processed_at is not None
    triggers = [row.trigger for row in await rows(db, Deployment)]
    assert triggers.count(DeploymentTrigger.PLAN_CHANGE) == 1


async def test_events_without_an_id_are_told_apart_by_their_body(client, db, owner, headers):
    sub_id = await checkout(client, db, headers)
    body = event_body("subscription.activated", sub_id, "active")
    assert (await deliver(client, body, event_id=None)).json() == {"status": "applied"}
    assert (await deliver(client, body, event_id=None)).json() == {"status": "duplicate"}
    later = event_body("subscription.charged", sub_id, "active", at=T0 + 5)
    assert (await deliver(client, later, event_id=None)).json() == {"status": "applied"}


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
    assert [r.json() for r in (unknown, other, odd)] == [{"status": "ignored"}] * 3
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

    new = await checkout(client, db, live, 7)
    assert billing.cancellations == []  # nothing is stopped until the new one is paid
    body = event_body("subscription.activated", new, "active", at=T0 + 60)
    assert (await deliver(client, body)).json() == {"status": "applied"}
    # A halted subscription can still be revived and charged, so it is cancelled now.
    assert billing.cancellations == [(old, False)]
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID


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
    assert "You cancelled the paid plan" in page and "Paid plan ends" in page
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
    assert "You cancelled the paid plan" in await read(client, "/app/billing")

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
    assert "You cancelled the paid plan" not in page and "Your change is in place" in page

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


async def test_unpaid_and_ended_subscriptions_are_not_checked(client, db, owner, billing, headers):
    sub_id = await checkout(client, db, headers)  # created, never paid
    assert await reconcile_all(db, billing) == {}
    await deliver(client, event_body("subscription.cancelled", sub_id, "cancelled"))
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
    await checkout(client, db, globex_headers, 3)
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
