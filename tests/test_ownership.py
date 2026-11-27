"""Who owns an organisation: the Google account that proved it, never whoever holds
an email address later, with one verified way for ownership to move."""

from httpx2 import AsyncClient
from sqlalchemy import select

from app.db import Database
from app.models import Organization, OrgStatus, User
from app.services import accounts
from app.services.accounts import GoogleIdentity
from app.services.deploy import organizations_to_sync
from tests.helpers import HTMX, sign_in


def identity(email: str, sub: str) -> GoogleIdentity:
    return GoogleIdentity(sub=sub, email=email, domain=email.partition("@")[2])


async def organisation(db: Database, org_id) -> Organization:
    async with db.session() as session:
        return await session.get(Organization, org_id)


async def as_new_google_account(db: Database, email: str) -> User:
    """Sign in with the same address under a Google account we have not seen."""
    async with db.session() as session:
        return await accounts.sign_in(session, identity(email, f"another-account-{email}"))


# --- An address that changes hands ------------------------------------------------------


async def test_the_owners_address_under_a_new_google_account_gets_no_access(
    client: AsyncClient, db, make_owner
):
    owner = await make_owner("admin@acme.test")
    old_session = sign_in(client, owner)
    assert (await client.get("/app")).status_code == 200

    newcomer = await as_new_google_account(db, "admin@acme.test")
    assert newcomer.id == owner.id  # the same row: one user per address

    # The earlier Google account's session no longer opens anything.
    response = await client.get("/app", headers=old_session)
    assert response.status_code == 303 and response.headers["location"] == "/signup"

    # The new account is not the owner: every page is closed to it.
    sign_in(client, newcomer)
    for path in ("/app", "/app/settings", "/app/billing", "/app/employees", "/app/setup"):
        denied = await client.get(path)
        assert denied.status_code == 403, path
    page = (await client.get("/app")).text
    assert "by a different Google account" in page and "It keeps running as before" in page
    assert 'action="/app/setup/take-over"' in page


async def test_a_changed_address_does_not_pause_the_organisation(db, make_owner):
    """Someone who was merely given the address must not be able to stop the hourly
    sync, or anything else, for the whole company."""
    owner = await make_owner("admin@acme.test")
    before = await organisation(db, owner.org_id)
    await as_new_google_account(db, "admin@acme.test")

    after = await organisation(db, owner.org_id)
    assert after.status == OrgStatus.CONNECTED
    assert (after.owner_user_id, after.owner_google_sub) == (owner.id, before.owner_google_sub)
    async with db.session() as session:
        assert await organizations_to_sync(session) == [owner.org_id]


async def test_the_new_holder_takes_over_only_by_proving_they_are_a_super_admin(
    client: AsyncClient, db, make_owner
):
    owner = await make_owner("admin@acme.test")
    newcomer = await as_new_google_account(db, "admin@acme.test")
    headers = sign_in(client, newcomer)

    # The ordinary connection check is closed to them as well.
    assert (await client.post("/app/setup/verify", headers={**headers, **HTMX})).status_code == 403

    response = await client.post("/app/setup/take-over", headers=headers)
    assert response.status_code == 303 and response.headers["location"] == "/app"
    organization = await organisation(db, owner.org_id)
    assert organization.owner_google_sub == newcomer.google_sub
    assert (await client.get("/app")).status_code == 200


async def test_a_new_holder_who_is_not_a_super_admin_gets_nothing(
    client: AsyncClient, db, make_owner
):
    # The fake Google treats an address starting with "notadmin" as an ordinary user.
    owner = await make_owner("notadmin@acme.test")
    before = await organisation(db, owner.org_id)
    newcomer = await as_new_google_account(db, "notadmin@acme.test")
    headers = sign_in(client, newcomer)

    response = await client.post("/app/setup/take-over", headers=headers)
    assert response.status_code == 403
    assert "This account is not a Workspace super admin" in response.text
    after = await organisation(db, owner.org_id)
    assert (after.owner_google_sub, after.status) == (before.owner_google_sub, OrgStatus.CONNECTED)
    assert (await client.get("/app")).status_code == 403


async def test_a_colleagues_address_changing_hands_affects_nobody_else(db, make_owner, make_user):
    owner = await make_owner("admin@acme.test")
    colleague = await make_user("bea@acme.test")
    again = await as_new_google_account(db, "bea@acme.test")
    assert again.id == colleague.id and again.google_sub != colleague.google_sub

    organization = await organisation(db, owner.org_id)
    assert (organization.owner_user_id, organization.status) == (owner.id, OrgStatus.CONNECTED)


async def test_a_session_without_the_google_account_is_refused(client: AsyncClient, db, make_owner):
    owner = await make_owner("admin@acme.test")
    sign_in(client, owner)
    assert (await client.get("/app")).status_code == 200

    # A cookie that names the user but not the Google account that signed in.
    owner.google_sub = None
    sign_in(client, owner)
    response = await client.get("/app")
    assert response.status_code == 303 and response.headers["location"] == "/signup"


async def test_connecting_records_the_google_account_that_proved_it(
    client: AsyncClient, db, make_user
):
    user = await make_user("admin@new.test")
    headers = sign_in(client, user)
    assert (await client.post("/app/setup/verify", headers={**headers, **HTMX})).status_code == 200
    organization = await organisation(db, user.org_id)
    assert (organization.owner_user_id, organization.owner_google_sub) == (user.id, user.google_sub)
    async with db.session() as session:
        fresh = (await session.execute(select(User).where(User.id == user.id))).scalar_one()
        assert fresh.owns(fresh.organization)


# --- Taking over ------------------------------------------------------------------------


async def test_another_super_admin_can_take_over(client: AsyncClient, db, make_owner, make_user):
    owner = await make_owner("admin@acme.test")
    colleague = await make_user("bea@acme.test")

    headers = sign_in(client, colleague)
    page = await client.get("/app")
    assert page.status_code == 403
    assert "Your company is already set up" in page.text and "admin@acme.test" in page.text
    assert 'action="/app/setup/take-over"' in page.text

    response = await client.post("/app/setup/take-over", headers=headers)
    assert response.status_code == 303 and response.headers["location"] == "/app"
    organization = await organisation(db, owner.org_id)
    assert (organization.owner_user_id, organization.owner_google_sub) == (
        colleague.id,
        colleague.google_sub,
    )
    assert organization.status == OrgStatus.CONNECTED
    assert (await client.get("/app")).status_code == 200

    # The earlier owner is shut out at once, on every page.
    sign_in(client, owner)
    for path in ("/app", "/app/settings", "/app/billing"):
        denied = await client.get(path)
        assert denied.status_code == 403 and "bea@acme.test" in denied.text, path


async def test_take_over_is_refused_for_someone_who_is_not_a_super_admin(
    client: AsyncClient, db, make_owner, make_user
):
    owner = await make_owner("admin@acme.test")
    headers = sign_in(client, await make_user("notadmin@acme.test"))

    response = await client.post("/app/setup/take-over", headers=headers)
    assert response.status_code == 403
    assert "This account is not a Workspace super admin" in response.text
    assert (await organisation(db, owner.org_id)).owner_user_id == owner.id
    assert (await client.get("/app")).status_code == 403


async def test_take_over_stays_within_the_workspace_account_that_was_connected(
    client: AsyncClient, db, make_owner, make_user
):
    owner = await make_owner("admin@acme.test")
    # The domain has since moved to another Google Workspace account.
    async with db.session() as session:
        (await session.get(Organization, owner.org_id)).google_customer_id = "C-somewhere-else"
        await session.commit()
    headers = sign_in(client, await make_user("bea@acme.test"))

    response = await client.post("/app/setup/take-over", headers=headers)
    assert response.status_code == 403
    assert "moved to another Google Workspace account" in response.text
    assert (await organisation(db, owner.org_id)).owner_user_id == owner.id


async def test_take_over_is_left_alone_when_google_cannot_be_asked(
    client: AsyncClient, db, make_owner, make_user
):
    owner = await make_owner("admin@acme.test")
    headers = sign_in(client, await make_user("outage@acme.test"))
    response = await client.post("/app/setup/take-over", headers=headers)
    assert response.status_code == 403 and "did not complete" in response.text
    assert (await organisation(db, owner.org_id)).owner_user_id == owner.id


async def test_take_over_needs_a_session_and_a_token_and_only_reaches_your_own_domain(
    client: AsyncClient, db, make_owner, make_user
):
    acme = await make_owner("admin@acme.test")
    globex = await make_owner("admin@globex.test")
    assert (await client.post("/app/setup/take-over")).status_code == 403  # no token

    # The owner of another company can only ever act on their own organisation.
    headers = sign_in(client, globex)
    response = await client.post("/app/setup/take-over", headers=headers)
    assert response.status_code == 303 and response.headers["location"] == "/app"
    assert (await organisation(db, acme.org_id)).owner_user_id == acme.id
    assert (await organisation(db, globex.org_id)).owner_user_id == globex.id

    # Signed out.
    client.cookies.clear()
    sign_in(client, None)
    response = await client.post(
        "/app/setup/take-over", headers={"X-CSRF-Token": "test-csrf-token"}
    )
    assert response.status_code == 303 and response.headers["location"] == "/signup"
