"""Helpers for tests that need a signed-in browser session."""

import base64
import html as html_module
import json
import re

import itsdangerous
from httpx2 import AsyncClient

from app.config import get_settings
from app.main import SESSION_COOKIE
from app.models import User
from app.tasks import procrastinate_app
from app.tasks.context import WorkerContext, set_context
from app.web.csrf import CSRF_HEADER, CSRF_SESSION_KEY
from app.web.deps import SESSION_SUB_KEY, SESSION_USER_KEY

CSRF_TOKEN = "test-csrf-token"
HTMX = {"HX-Request": "true"}


def session_cookie(data: dict) -> str:
    """A session cookie exactly as Starlette's SessionMiddleware would issue it."""
    signer = itsdangerous.TimestampSigner(get_settings().secret_key.get_secret_value())
    return signer.sign(base64.b64encode(json.dumps(data).encode())).decode()


def sign_in(client: AsyncClient, user: User | None) -> dict[str, str]:
    """Give `client` a signed-in session. Returns headers that pass the CSRF check.

    Pass `user=None` for a session that has a CSRF token but nobody signed in.
    """
    data = {CSRF_SESSION_KEY: CSRF_TOKEN}
    if user is not None:
        data[SESSION_USER_KEY] = str(user.id)
        data[SESSION_SUB_KEY] = user.google_sub
    # Same domain the cookie jar files server cookies under, so that a later
    # Set-Cookie from the app (for example on sign-out) replaces this one.
    client.cookies.delete(SESSION_COOKIE) if SESSION_COOKIE in client.cookies else None
    client.cookies.set(SESSION_COOKIE, session_cookie(data), domain="testserver.local")
    return {CSRF_HEADER: CSRF_TOKEN}


# --- The designer form ---------------------------------------------------------------

# What the designer form posts for an untouched default design.
BASE_FORM = {
    "template": "classic",
    "primary_color": "#1d4ed8",
    "text_color": "#1f2937",
    "font_family": "Arial",
    "font_size": "medium",
    "logo_asset_id": "",
    "logo_width": "120",
    "logo_link_url": "",
    "show_photo": "1",
    "show_job_title": "1",
    "show_department": "1",
    "show_phone_work": "1",
    "show_phone_mobile": "1",
    "show_email": "1",
    "company_name": "Acme",
    "company_tagline": "",
    "company_address": "",
    "company_phone": "",
    "company_website_url": "https://acme.test",
    "social_linkedin": "",
    "social_x": "",
    "social_facebook": "",
    "social_instagram": "",
    "social_youtube": "",
    "social_github": "",
}


def form(**changes) -> dict[str, str]:
    """BASE_FORM with changes. Pass `name=None` to leave a field (a checkbox) out."""
    data = {**BASE_FORM, **{k: v for k, v in changes.items() if v is not None}}
    for name, value in changes.items():
        if value is None:
            data.pop(name, None)
    return data


def preview_of(response_text: str) -> str:
    """The signature HTML inside the preview frame of a response."""
    match = re.search(r'srcdoc="([^"]*)"', response_text)
    assert match, "no preview frame in response"
    document = html_module.unescape(match.group(1))
    return document.split("<body>", 1)[1].rsplit("</body>", 1)[0]


# --- Background jobs ------------------------------------------------------------------


async def run_queue(client: AsyncClient, queue: str) -> None:
    """Run the jobs waiting on one queue now, in-process, with the app's own services.

    The `run_jobs` fixture runs every queue. This is for tests that want one kind of
    work done (a webhook event applied, say) while other jobs stay queued.
    """
    app = client._transport.app
    set_context(
        WorkerContext(
            db=app.state.db,
            google=app.state.google,
            storage=app.state.storage,
            billing=app.state.billing,
        )
    )
    await procrastinate_app.run_worker_async(queues=[queue], wait=False)


async def ensure_queue_schema() -> None:
    """Install the real job queue's tables in the test database, as
    `python -m app.cli migrate` does. Only the few tests that look at the real queue
    need it; everything else uses the in-memory one.

    Done over a plain connection, not through the queue library's app: in most tests
    that app is connected to the in-memory queue.
    """
    import psycopg
    from procrastinate.schema import SchemaManager

    dsn = get_settings().database_dsn
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as connection:
        row = await (
            await connection.execute("SELECT to_regclass('procrastinate_jobs')")
        ).fetchone()
        if not (row and row[0]):
            await connection.execute(SchemaManager.get_schema())
