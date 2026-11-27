"""Settings: the organisation's name, disconnecting the domain, deleting the account."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient
from sqlalchemy import func, select

from app.billing.base import BillingRefused, BillingUnavailable, RemoteSubscription
from app.billing.fake import FakeBillingGateway
from app.db import Database
from app.google.base import GoogleGateways
from app.models import (
    Asset,
    AssetKind,
    Banner,
    Base,
    BillingEvent,
    CheckoutAttempt,
    Deployment,
    Organization,
    OrgStatus,
    PendingFileRemoval,
    Plan,
    Subscription,
    TrackedLink,
    User,
)
from app.services import billing as billing_service
from app.services import offboarding
from app.services.deploy import organizations_to_sync
from app.services.sync import sync_org
from app.storage import check_prefix
from app.storage.local import LocalStorage
from app.storage.r2 import R2Storage
from app.tasks.offboarding import REPORT_AFTER_FAILURES, sweep_files
from tests.fakes import ScriptedGmail
from tests.helpers import HTMX, form, sign_in

APPLY = "/app/designer/apply"
PLAN = "plan_fake_monthly"
BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/141.0 Safari/537.36"}


@pytest.fixture
def mail(app: FastAPI) -> ScriptedGmail:
    gmail = ScriptedGmail()
    app.state.google = GoogleGateways(directory=app.state.google.directory, gmail=gmail)
    return gmail


@pytest.fixture
def billing(app: FastAPI) -> FakeBillingGateway:
    return app.state.billing


@pytest.fixture
async def owner(app: FastAPI, db: Database, make_owner, mail) -> User:
    user = await make_owner("admin@acme.test")
    assert (await sync_org(db, app.state.google, app.state.storage, user.org_id)).ok
    return user


@pytest.fixture
async def headers(client: AsyncClient, owner) -> dict[str, str]:
    return sign_in(client, owner)


@pytest.fixture
async def live(client: AsyncClient, headers, run_jobs, mail) -> dict[str, str]:
    """The default design applied to every mailbox."""
    await client.post("/app/designer/start", data={"template": "classic"}, headers=headers)
    response = await client.post(APPLY, data=form(), headers={**headers, **HTMX})
    assert response.status_code == 200, response.text
    await run_jobs()
    return headers


async def organisation(db: Database, org_id) -> Organization | None:
    async with db.session() as session:
        return await session.get(Organization, org_id)


async def rows_per_table(db: Database, org_id) -> dict[str, int]:
    """How many rows each table holds for an organisation."""
    counts = {}
    async with db.session() as session:
        for table in Base.metadata.sorted_tables:
            if "org_id" in table.c:
                query = select(func.count()).select_from(table).where(table.c.org_id == org_id)
                counts[table.name] = (await session.execute(query)).scalar_one()
    return counts


async def subscribe(
    db: Database, billing: FakeBillingGateway, org_id, sub_id: str, status: str, seats: int = 5
) -> None:
    """Put the organisation on a subscription in the given state, here and at "Razorpay"."""
    end = datetime.now(UTC) + timedelta(days=20)
    billing.put(RemoteSubscription(sub_id, PLAN, status, seats, end - timedelta(days=30), end))
    async with db.session() as session:
        session.add(
            Subscription(
                org_id=org_id,
                razorpay_subscription_id=sub_id,
                razorpay_plan_id=PLAN,
                status=status,
                quantity=seats,
                current_end=end,
            )
        )
        organization = await session.get(Organization, org_id)
        if status == "active":
            organization.plan, organization.paid_seats = Plan.PAID, seats
        await session.commit()


# --- Organisation name ----------------------------------------------------------------


async def test_settings_page_shows_the_name_and_the_ways_to_leave(client, owner, headers):
    page = (await client.get("/app/settings")).text
    assert 'name="name"' in page and 'value="acme.test"' in page
    assert 'action="/app/settings/disconnect"' in page
    assert 'action="/app/settings/delete"' in page
    assert "Type <span" in page and "acme.test</span> to confirm" in page


async def test_organisation_name_can_be_changed(client, db, owner, headers):
    data = {"name": "  Acme   Industries ", "daily_enforce": "1", "tracking_enabled": "1"}
    response = await client.post("/app/settings", data=data, headers=headers)
    assert response.status_code == 200 and "Settings saved" in response.text
    assert (await organisation(db, owner.org_id)).name == "Acme Industries"
    assert "Acme Industries" in (await client.get("/app")).text


@pytest.mark.parametrize(
    ("name", "message"),
    [("   ", "Enter your organisation"), ("x" * 121, "Use 120 characters or fewer")],
)
async def test_bad_name_saves_nothing(client, db, owner, headers, name, message):
    # daily_enforce is left out, which would switch it off if the form were saved.
    response = await client.post("/app/settings", data={"name": name}, headers=headers)
    assert response.status_code == 422
    assert message in response.text and "Settings saved" not in response.text
    organization = await organisation(db, owner.org_id)
    assert (organization.name, organization.daily_enforce) == ("acme.test", True)


async def test_name_is_escaped(client, db, owner, headers):
    data = {"name": '<script>alert("x")</script>', "daily_enforce": "1", "tracking_enabled": "1"}
    await client.post("/app/settings", data=data, headers=headers)
    for path in ("/app/settings", "/app"):
        page = (await client.get(path)).text
        assert "<script>alert" not in page and "&lt;script&gt;alert" in page


# --- Disconnect -----------------------------------------------------------------------


async def test_disconnect_stops_reading_and_writing(client, db, owner, live, mail, run_jobs):
    written = len(mail.writes)
    # An "Apply to everyone" is under way when the admin disconnects.
    await client.post(APPLY, data=form(company_tagline="New"), headers={**live, **HTMX})

    response = await client.post("/app/settings/disconnect", headers=live)
    assert response.status_code == 303
    # Every write has stopped, and the dashboard is told so.
    assert response.headers["location"] == "/app?disconnected=stopped"
    assert (await organisation(db, owner.org_id)).status == OrgStatus.DISCONNECTED
    assert (
        "no mailbox will be changed from now on"
        in (await client.get(response.headers["location"])).text
    )

    # The mailbox jobs still in the queue do nothing, and the run shows as stopped.
    await run_jobs()
    assert len(mail.writes) == written
    async with db.session() as session:
        deployments = list((await session.execute(select(Deployment))).scalars())
        assert not any(deployment.in_progress for deployment in deployments)
        # The hourly sync and the daily re-apply skip the organisation.
        assert await organizations_to_sync(session) == []


async def test_disconnected_account_keeps_everything_and_explains_itself(client, db, owner, live):
    before = await rows_per_table(db, owner.org_id)
    await client.post("/app/settings/disconnect", headers=live)
    assert await rows_per_table(db, owner.org_id) == before

    dashboard = (await client.get("/app")).text
    assert "is disconnected from your Google Workspace" in dashboard
    assert 'href="/app/setup"' in dashboard
    # Only the pages that still work are offered.
    assert 'href="/app/settings"' in dashboard and 'href="/app/billing"' in dashboard
    assert '<a href="/app/designer" class="hover:text-slate-900">' not in dashboard

    settings = (await client.get("/app/settings")).text
    assert "This domain is disconnected" in settings and ">\n        Reconnect" in settings
    assert 'action="/app/settings/disconnect"' not in settings
    assert 'action="/app/settings/delete"' in settings
    # Pages that need the connection send the admin to the setup wizard.
    assert (await client.get("/app/employees")).headers["location"] == "/app/setup"


async def test_disconnect_warns_that_a_paid_plan_keeps_running(client, db, owner, headers, billing):
    assert "still charged" not in (await client.get("/app/settings")).text
    await subscribe(db, billing, owner.org_id, "sub_active", "active")
    assert (
        "Your paid plan keeps running and is still charged"
        in (await client.get("/app/settings")).text
    )

    await client.post("/app/settings/disconnect", headers=headers)
    assert billing.cancellations == []  # disconnecting never touches the subscription
    assert (await organisation(db, owner.org_id)).plan == Plan.PAID


async def test_reconnecting_through_the_wizard(client, db, owner, headers):
    await client.post("/app/settings/disconnect", headers=headers)
    response = await client.post("/app/setup/verify", headers={**headers, **HTMX})
    assert response.status_code == 200
    assert (await organisation(db, owner.org_id)).status == OrgStatus.CONNECTED


async def test_saving_settings_while_disconnected_starts_no_deployment(client, db, owner, live):
    await client.post("/app/settings/disconnect", headers=live)
    async with db.session() as session:
        before = (await session.execute(select(func.count()).select_from(Deployment))).scalar_one()
    # Click counting switched off: connected, this would rewrite every mailbox.
    response = await client.post("/app/settings", data={"name": "Acme"}, headers=live)
    assert response.status_code == 200 and "See progress" not in response.text
    async with db.session() as session:
        after = (await session.execute(select(func.count()).select_from(Deployment))).scalar_one()
    assert after == before
    assert (await organisation(db, owner.org_id)).tracking_enabled is False


# --- Delete account -------------------------------------------------------------------


@pytest.mark.parametrize("typed", ["", "acme", "delete", "acme.test.evil"])
async def test_delete_needs_the_domain_typed(client, db, owner, headers, typed):
    response = await client.post("/app/settings/delete", data={"confirm": typed}, headers=headers)
    assert response.status_code == 422
    assert "Type acme.test exactly to confirm" in response.text
    assert await organisation(db, owner.org_id) is not None


async def test_delete_removes_every_row_and_file(
    app, client, db, owner, live, run_jobs, make_owner, billing
):
    storage: LocalStorage = app.state.storage
    folder = Path(storage.root) / "orgs" / str(owner.org_id)
    await storage.put(f"orgs/{owner.org_id}/logos/abc.png", b"logo", "image/png")
    async with db.session() as session:
        asset = Asset(
            org_id=owner.org_id,
            kind=AssetKind.BANNER,
            storage_key=f"orgs/{owner.org_id}/logos/abc.png",
            url="http://testserver/media/x",
            width=1,
            height=1,
            content_type="image/png",
            bytes=4,
        )
        session.add(asset)
        await session.flush()
        # A banner refers to its image, and the database refuses to delete an image
        # a banner still uses. Deleting the account has to cope with that.
        session.add(
            Banner(
                org_id=owner.org_id,
                asset_id=asset.id,
                target_url="https://acme.test/offer",
                alt_text="Offer",
                is_active=True,
            )
        )
        # A checkout that was started once.
        session.add(CheckoutAttempt(org_id=owner.org_id, seats=5, resolved_at=datetime.now(UTC)))
        await session.commit()
        token = (await session.execute(select(TrackedLink.token))).scalars().first()
    await subscribe(db, billing, owner.org_id, "sub_old", "cancelled")
    # A click, so that the click table has a row too.
    assert (await client.get(f"/c/{token}", headers=BROWSER)).status_code == 302

    # Another customer, who must not be affected.
    other = await make_owner("admin@other.test")
    await storage.put(f"orgs/{other.org_id}/logos/keep.png", b"keep", "image/png")

    before = await rows_per_table(db, owner.org_id)
    assert all(count > 0 for count in before.values()), before
    assert folder.is_dir()

    response = await client.post(
        "/app/settings/delete", data={"confirm": " ACME.test "}, headers=live
    )
    assert response.status_code == 200
    assert "Your account has been deleted" in response.text
    assert "acme.test" in response.text

    assert await organisation(db, owner.org_id) is None
    assert set((await rows_per_table(db, owner.org_id)).values()) == {0}

    # The other customer is untouched.
    assert await organisation(db, other.org_id) is not None
    assert (await rows_per_table(db, other.org_id))["users"] == 1
    assert (Path(storage.root) / "orgs" / str(other.org_id) / "logos" / "keep.png").is_file()

    # Signed out, and the old session opens nothing.
    assert (await client.get("/app")).headers["location"] == "/signup"
    # The worker removes the stored images. Jobs that were still queued for the
    # account find nothing and do nothing.
    assert folder.is_dir()
    await run_jobs()
    assert not folder.exists()
    assert (Path(storage.root) / "orgs" / str(other.org_id) / "logos" / "keep.png").is_file()


async def test_signing_in_again_after_deleting_starts_from_scratch(
    client, db, owner, headers, make_user
):
    await client.post("/app/settings/delete", data={"confirm": "acme.test"}, headers=headers)
    again = await make_user("admin@acme.test")
    assert again.id != owner.id and again.org_id != owner.org_id
    organization = await organisation(db, again.org_id)
    assert (organization.status, organization.owner_user_id) == (OrgStatus.PENDING, None)


async def test_delete_cancels_every_open_subscription(client, db, owner, headers, billing):
    await subscribe(db, billing, owner.org_id, "sub_active", "active")
    await subscribe(db, billing, owner.org_id, "sub_next", "authenticated")
    await subscribe(db, billing, owner.org_id, "sub_unpaid", "created")
    await subscribe(db, billing, owner.org_id, "sub_halted", "halted")
    await subscribe(db, billing, owner.org_id, "sub_done", "cancelled")

    response = await client.post(
        "/app/settings/delete", data={"confirm": "acme.test"}, headers=headers
    )
    assert response.status_code == 200
    # Everything Razorpay could still charge, or let someone pay for, is cancelled
    # there at once. What had already ended is left alone.
    assert sorted(billing.cancellations) == [
        ("sub_active", False),
        ("sub_halted", False),
        ("sub_next", False),
        ("sub_unpaid", False),
    ]
    assert all(
        billing.subscriptions[name].status == "cancelled"
        for name in ("sub_active", "sub_next", "sub_unpaid", "sub_halted")
    )
    assert await organisation(db, owner.org_id) is None


async def test_delete_is_refused_while_a_subscription_cannot_be_cancelled(
    app, client, db, owner, headers, billing
):
    await subscribe(db, billing, owner.org_id, "sub_active", "active")
    await app.state.storage.put(f"orgs/{owner.org_id}/logos/abc.png", b"logo", "image/png")
    before = await rows_per_table(db, owner.org_id)
    billing.fail_with = BillingUnavailable("down")

    response = await client.post(
        "/app/settings/delete", data={"confirm": "acme.test"}, headers=headers
    )
    assert response.status_code == 502
    assert "could not be cancelled just now, so nothing was deleted" in response.text
    # Nothing is gone, and the admin is still signed in and can try again.
    assert await rows_per_table(db, owner.org_id) == before
    assert (Path(app.state.storage.root) / "orgs" / str(owner.org_id)).is_dir()
    assert (await client.get("/app")).status_code == 200

    billing.fail_with = None
    response = await client.post(
        "/app/settings/delete", data={"confirm": "acme.test"}, headers=headers
    )
    assert response.status_code == 200
    assert await organisation(db, owner.org_id) is None


async def test_payment_event_records_outlive_the_account(client, db, owner, headers):
    async with db.session() as session:
        session.add(
            BillingEvent(razorpay_event_id="evt_1", event_type="subscription.charged", payload={})
        )
        await session.commit()
    await client.post("/app/settings/delete", data={"confirm": "acme.test"}, headers=headers)
    async with db.session() as session:
        kept = (await session.execute(select(func.count()).select_from(BillingEvent))).scalar_one()
    assert kept == 1


async def pending(db: Database) -> list[PendingFileRemoval]:
    async with db.session() as session:
        return list((await session.execute(select(PendingFileRemoval))).scalars())


async def test_the_files_to_remove_are_on_record_even_if_nothing_can_be_queued(
    app, client, db, owner, headers, monkeypatch
):
    storage = app.state.storage
    folder = Path(storage.root) / "orgs" / str(owner.org_id)
    await storage.put(f"orgs/{owner.org_id}/logos/abc.png", b"logo", "image/png")

    async def queue_is_down() -> None:
        raise RuntimeError("the job queue is unreachable")

    monkeypatch.setattr("app.web.settings.request_sweep", queue_is_down)
    response = await client.post(
        "/app/settings/delete", data={"confirm": "acme.test"}, headers=headers
    )
    assert response.status_code == 200
    assert await organisation(db, owner.org_id) is None
    # Saved with the deletion itself, so it does not depend on the queue.
    (record,) = await pending(db)
    assert record.prefix == f"orgs/{owner.org_id}/"
    assert folder.is_dir()

    # The worker's next scheduled sweep removes the files.
    assert await sweep_files(db, storage) == {"swept": 1, "files": 6, "failed": 0, "closed": 0}
    assert not folder.exists()


async def test_a_sweep_that_fails_is_counted_and_tried_again(
    app, client, db, owner, headers, monkeypatch, caplog
):
    storage = app.state.storage
    folder = Path(storage.root) / "orgs" / str(owner.org_id)
    await client.post("/app/settings/delete", data={"confirm": "acme.test"}, headers=headers)
    working = storage.delete_prefix

    async def down(prefix: str) -> int:
        raise RuntimeError("storage is down")

    monkeypatch.setattr(storage, "delete_prefix", down)
    for expected in range(1, REPORT_AFTER_FAILURES + 1):
        counts = await sweep_files(db, storage)
        assert (counts["failed"], counts["closed"]) == (1, 0)
        (record,) = await pending(db)
        assert record.failures == expected and "storage is down" in record.last_error
    # Reported as an error after an hour of failures, not on every try.
    errors = [r for r in caplog.records if r.levelname == "ERROR" and "not removed" in r.message]
    assert len(errors) == 1
    assert folder.is_dir()

    monkeypatch.setattr(storage, "delete_prefix", working)
    assert (await sweep_files(db, storage))["failed"] == 0
    (record,) = await pending(db)
    assert (record.failures, record.last_error) == (0, None)
    assert not folder.exists()


async def test_a_photo_uploaded_after_the_first_sweep_is_removed_by_a_later_one(
    app, client, db, owner, headers
):
    """A directory sync that was running when the account was deleted."""
    storage = app.state.storage
    prefix = f"orgs/{owner.org_id}/"
    await client.post("/app/settings/delete", data={"confirm": "acme.test"}, headers=headers)
    await sweep_files(db, storage)
    assert not (Path(storage.root) / "orgs" / str(owner.org_id)).exists()

    # The sync finishes its upload afterwards.
    await storage.put(f"{prefix}photos/late.jpg", b"late", "image/jpeg")
    hour_later = datetime.now(UTC) + timedelta(hours=1)
    assert (await sweep_files(db, storage, now=hour_later))["files"] == 1
    assert len(await pending(db)) == 1  # still being watched

    # After a day of sweeps the record is closed.
    day_later = datetime.now(UTC) + timedelta(hours=25)
    assert (await sweep_files(db, storage, now=day_later))["closed"] == 1
    assert await pending(db) == []


async def test_a_record_for_a_folder_wider_than_one_organisation_removes_nothing(app, db):
    storage = app.state.storage
    await storage.put("orgs/someone/logos/keep.png", b"keep", "image/png")
    async with db.session() as session:
        session.add(PendingFileRemoval(prefix="orgs/"))
        await session.commit()
    assert (await sweep_files(db, storage))["failed"] == 1
    assert (Path(storage.root) / "orgs" / "someone" / "logos" / "keep.png").is_file()


async def test_only_the_owner_can_disconnect_or_delete(client, db, owner, make_user):
    colleague = await make_user("bea@acme.test")
    headers = sign_in(client, colleague)
    for path, data in (
        ("/app/settings/disconnect", {}),
        ("/app/settings/delete", {"confirm": "acme.test"}),
        ("/app/settings", {"name": "Mine now"}),
    ):
        assert (await client.post(path, data=data, headers=headers)).status_code == 403
    organization = await organisation(db, owner.org_id)
    assert (organization.status, organization.name) == (OrgStatus.CONNECTED, "acme.test")


async def test_leaving_needs_a_csrf_token_and_a_session(client, db, owner, headers):
    for path in ("/app/settings/disconnect", "/app/settings/delete"):
        assert (await client.post(path, data={"confirm": "acme.test"})).status_code == 403
    client.cookies.clear()
    assert (
        await client.post("/app/settings/delete", data={"confirm": "acme.test"})
    ).status_code == 403
    assert await organisation(db, owner.org_id) is not None


async def test_an_organisation_still_being_set_up_is_sent_to_the_wizard(client, db, make_user):
    headers = sign_in(client, await make_user("admin@new.test"))
    response = await client.post(
        "/app/settings/delete", data={"confirm": "new.test"}, headers=headers
    )
    assert response.status_code == 303 and response.headers["location"] == "/app/setup"


# --- Closing subscriptions ------------------------------------------------------------


async def test_close_all_accepts_a_refusal_when_razorpay_has_already_ended_it(
    db, owner, billing, monkeypatch
):
    await subscribe(db, billing, owner.org_id, "sub_active", "active")
    billing.put(RemoteSubscription("sub_active", PLAN, "cancelled", 5))

    async def refuse(subscription_id, *, at_cycle_end):
        raise BillingRefused("already cancelled")

    monkeypatch.setattr(billing, "cancel_subscription", refuse)
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        assert await billing_service.close_all(session, billing, organization) == 1
        rows = await billing_service.list_subscriptions(session, owner.org_id)
    assert [row.status for row in rows] == ["cancelled"]


async def test_close_all_gives_up_when_a_refused_subscription_is_still_alive(
    db, owner, billing, monkeypatch
):
    await subscribe(db, billing, owner.org_id, "sub_active", "active")

    async def refuse(subscription_id, *, at_cycle_end):
        raise BillingRefused("no")

    monkeypatch.setattr(billing, "cancel_subscription", refuse)
    async with db.session() as session:
        organization = await session.get(Organization, owner.org_id)
        with pytest.raises(BillingRefused):
            await billing_service.close_all(session, billing, organization)


# --- Storage --------------------------------------------------------------------------


async def test_local_storage_removes_one_folder(tmp_path):
    storage = LocalStorage(tmp_path, "http://testserver/media")
    await storage.put("orgs/a/logos/1.png", b"1", "image/png")
    await storage.put("orgs/a/photos/2.jpg", b"2", "image/jpeg")
    await storage.put("orgs/b/logos/3.png", b"3", "image/png")

    assert await storage.delete_prefix("orgs/a/") == 2
    assert not (tmp_path / "orgs" / "a").exists()
    assert (tmp_path / "orgs" / "b" / "logos" / "3.png").is_file()
    assert await storage.delete_prefix("orgs/a/") == 0  # already gone


@pytest.mark.parametrize("prefix", ["", "/", "orgs/", "orgs", "orgs/a", "orgs/../", "orgs//", "a/"])
async def test_a_prefix_wider_than_one_organisation_is_refused(tmp_path, prefix):
    with pytest.raises(ValueError, match="refusing to delete"):
        check_prefix(prefix)
    storage = LocalStorage(tmp_path, "http://testserver/media")
    await storage.put("orgs/a/logos/1.png", b"1", "image/png")
    with pytest.raises(ValueError):
        await storage.delete_prefix(prefix)
    assert (tmp_path / "orgs" / "a" / "logos" / "1.png").is_file()


class _Bucket:
    """Stands in for the S3 client: lists and deletes keys in pages."""

    def __init__(self, keys: list[str], errors: list[dict] | None = None) -> None:
        self.keys = list(keys)
        self.errors = errors or []
        self.deleted: list[list[str]] = []

    def get_paginator(self, name: str) -> "_Bucket":
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket: str, Prefix: str):
        matching = [key for key in self.keys if key.startswith(Prefix)]
        pages = [matching[i : i + 2] for i in range(0, len(matching), 2)] or [[]]
        for page in pages:
            yield {"Contents": [{"Key": key} for key in page]} if page else {}

    def delete_objects(self, *, Bucket: str, Delete: dict) -> dict:
        self.deleted.append([item["Key"] for item in Delete["Objects"]])
        return {"Errors": self.errors}


def _r2(bucket: _Bucket) -> R2Storage:
    storage = R2Storage(
        account_id="acct",
        access_key_id="key",
        secret_access_key="secret",
        bucket="images",
        public_base_url="https://img.example.com",
    )
    storage._client = bucket
    return storage


async def test_r2_removes_every_page_of_one_folder():
    bucket = _Bucket(["orgs/a/1", "orgs/a/2", "orgs/a/3", "orgs/b/1"])
    assert await _r2(bucket).delete_prefix("orgs/a/") == 3
    assert bucket.deleted == [["orgs/a/1", "orgs/a/2"], ["orgs/a/3"]]


async def test_r2_with_nothing_to_remove_makes_no_delete_call():
    bucket = _Bucket(["orgs/b/1"])
    assert await _r2(bucket).delete_prefix("orgs/a/") == 0
    assert bucket.deleted == []


async def test_r2_reports_files_it_could_not_remove():
    bucket = _Bucket(["orgs/a/1"], errors=[{"Key": "orgs/a/1", "Code": "AccessDenied"}])
    with pytest.raises(RuntimeError, match="could not be removed"):
        await _r2(bucket).delete_prefix("orgs/a/")


async def test_storage_prefix_is_the_organisations_own_folder(owner):
    assert offboarding.storage_prefix(owner.organization) == f"orgs/{owner.org_id}/"
    check_prefix(offboarding.storage_prefix(owner.organization))
