"""Hardening: response headers, cookie flags, rate limits, error reporting, and the
public pages that explain what FooterPilot can access."""

import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import sentry_sdk
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app import google, observability
from app.config import get_settings
from app.db import Database
from app.google.base import SCOPE_DIRECTORY, SCOPE_GMAIL_SETTINGS
from app.main import MAX_REQUEST_BYTES, SESSION_COOKIE, create_app
from app.models import ClickEvent, LinkKind, TrackedLink
from app.observability import DATA_COLLECTION, init_sentry
from app.services.links import new_token
from app.web.auth import SIGN_IN_RATE_LIMIT
from app.web.ratelimit import RateLimiter
from app.web.security import content_security_policy
from app.web.templating import TEMPLATES_DIR
from tests.helpers import sign_in

BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/141.0 Safari/537.36"}


def directives(policy: str) -> dict[str, list[str]]:
    """A Content-Security-Policy as {directive: [sources]}."""
    parsed = {}
    for part in policy.split(";"):
        name, *sources = part.split()
        parsed[name] = sources
    return parsed


# --- Headers --------------------------------------------------------------------------


async def test_every_page_carries_the_security_headers(client: AsyncClient):
    response = await client.get("/")
    headers = response.headers
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert headers["permissions-policy"] == "geolocation=(), microphone=()"
    # Only sent over HTTPS, so not in development.
    assert "strict-transport-security" not in headers

    policy = directives(headers["content-security-policy"])
    assert policy["default-src"] == ["'self'"]
    assert policy["object-src"] == ["'none'"]
    assert policy["frame-ancestors"] == ["'none'"]
    assert policy["base-uri"] == ["'self'"]


async def test_scripts_may_only_come_from_this_app_and_razorpay(client: AsyncClient):
    policy = directives((await client.get("/")).headers["content-security-policy"])
    assert policy["script-src"] == ["'self'", "'unsafe-eval'", "https://*.razorpay.com"]
    # Inline scripts stay blocked: this is what stops injected markup from running code.
    assert "'unsafe-inline'" not in policy["script-src"]
    # The payment window is a frame from Razorpay.
    assert "https://*.razorpay.com" in policy["frame-src"]


async def test_error_pages_and_static_files_carry_the_headers_too(client: AsyncClient):
    for path in ("/no-such-page", "/static/favicon.svg", "/healthz"):
        response = await client.get(path)
        assert "content-security-policy" in response.headers, path
        assert response.headers["x-content-type-options"] == "nosniff", path


def test_templates_have_nothing_the_policy_would_block():
    """The policy forbids inline scripts and `on...` attributes, so a template that
    uses one would silently stop working. Scripts must be files under /static."""
    offenders = []
    for path in TEMPLATES_DIR.rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        for tag in re.findall(r"<script\b[^>]*>", text):
            if "src=" not in tag:
                offenders.append(f"{path.name}: inline <script>")
        if re.search(r"\son[a-z]+\s*=\s*[\"']", text):
            offenders.append(f"{path.name}: inline event handler")
        if "javascript:" in text:
            offenders.append(f"{path.name}: javascript: address")
    assert offenders == []


def test_external_scripts_are_limited_to_razorpay():
    hosts = set()
    for path in TEMPLATES_DIR.rglob("*.html"):
        hosts.update(re.findall(r'<script[^>]+src="(https?://[^/"]+)', path.read_text("utf-8")))
    assert hosts == {"https://checkout.razorpay.com"}


async def test_signed_in_pages_are_never_cached(client: AsyncClient, db, make_owner):
    headers = sign_in(client, await make_owner("admin@acme.test"))
    assert (await client.get("/app", headers=headers)).headers["cache-control"] == "no-store"
    assert (await client.get("/app/settings")).headers["cache-control"] == "no-store"
    assert (await client.get("/auth/google/login")).headers["cache-control"] == "no-store"
    # Public pages and static files stay cacheable.
    assert "cache-control" not in (await client.get("/")).headers
    assert "cache-control" not in (await client.get("/pricing")).headers


@pytest.fixture
async def production(job_queue, monkeypatch) -> AsyncIterator[FastAPI]:
    """The app as it is built when ENV=production (other settings as in tests)."""
    monkeypatch.setattr(get_settings(), "env", "production")
    application = create_app()
    async with application.router.lifespan_context(application):
        yield application


async def test_production_adds_hsts_and_drops_plain_http_images(production: FastAPI):
    transport = ASGITransport(app=production)
    async with AsyncClient(transport=transport, base_url="https://testserver") as http:
        response = await http.get("/")
    assert response.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
    images = directives(response.headers["content-security-policy"])["img-src"]
    assert images == ["'self'", "data:", "https:"]


async def test_development_allows_plain_http_images(client: AsyncClient):
    # Local storage and a local asset address are served without TLS.
    images = directives((await client.get("/")).headers["content-security-policy"])["img-src"]
    assert "http:" in images


async def test_session_cookie_flags_in_production(production: FastAPI):
    transport = ASGITransport(app=production)
    async with AsyncClient(transport=transport, base_url="https://testserver") as http:
        # Starting a sign-in stores its state in the session, which sets the cookie.
        response = await http.get("/auth/google/login")
    assert response.status_code == 302
    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie


async def test_session_cookie_is_httponly_in_development(client: AsyncClient):
    cookie = (await client.get("/auth/google/login")).headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie


def test_policy_text_is_one_line_of_known_directives():
    policy = content_security_policy(get_settings())
    assert "\n" not in policy
    assert set(directives(policy)) == {
        "default-src",
        "script-src",
        "style-src",
        "img-src",
        "font-src",
        "connect-src",
        "frame-src",
        "form-action",
        "base-uri",
        "object-src",
        "frame-ancestors",
    }


# --- Rate limits ----------------------------------------------------------------------


async def test_sign_in_is_rate_limited(client: AsyncClient):
    for _ in range(SIGN_IN_RATE_LIMIT):
        assert (await client.get("/auth/google/login")).status_code == 302
    blocked = await client.get("/auth/google/login")
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0
    assert "Too many requests" in blocked.text and "wait a minute" in blocked.text
    # The return from Google shares the limit.
    assert (await client.get("/auth/google/callback?code=x&state=y")).status_code == 429
    # Other pages are unaffected.
    assert (await client.get("/signup")).status_code == 200


@pytest.fixture
async def link(db: Database, make_owner) -> TrackedLink:
    owner = await make_owner("admin@acme.test")
    async with db.session() as session:
        row = TrackedLink(
            org_id=owner.org_id,
            token=new_token(),
            kind=LinkKind.WEBSITE,
            ref="",
            target_url="https://acme.test/",
        )
        session.add(row)
        await session.commit()
        return row


async def clicks(db: Database) -> int:
    async with db.session() as session:
        return (await session.execute(select(func.count()).select_from(ClickEvent))).scalar_one()


async def test_a_flood_of_clicks_still_redirects_but_is_not_counted(
    app: FastAPI, client: AsyncClient, db, link
):
    app.state.click_limiter = RateLimiter(3, 60)
    for _ in range(5):
        response = await client.get(f"/c/{link.token}", headers=BROWSER)
        # A link in an email must always open, whatever the caller is doing.
        assert response.status_code == 302
        assert response.headers["location"] == "https://acme.test/"
    assert await clicks(db) == 3


async def test_click_redirect_keeps_its_own_referrer_policy(client: AsyncClient, db, link):
    response = await client.get(f"/c/{link.token}", headers=BROWSER)
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert "content-security-policy" in response.headers


# --- Error reporting ------------------------------------------------------------------


def test_error_reporting_is_off_without_a_dsn(monkeypatch):
    monkeypatch.setattr(get_settings(), "sentry_dsn", "")
    monkeypatch.setattr(sentry_sdk, "init", lambda **_: pytest.fail("must not start"))
    assert init_sentry(get_settings(), "web") is False


def test_error_reporting_sends_no_personal_data(monkeypatch):
    started = {}
    monkeypatch.setattr(get_settings(), "sentry_dsn", "https://public@sentry.invalid/1")
    monkeypatch.setattr(sentry_sdk, "init", lambda **options: started.update(options))
    assert init_sentry(get_settings(), "worker") is True

    assert started["dsn"] == "https://public@sentry.invalid/1"
    assert started["environment"] == "dev"
    assert started["max_request_body_size"] == "never"
    assert started["data_collection"] is observability.DATA_COLLECTION


def test_error_reporting_options_are_understood_by_the_sdk():
    """The SDK must accept our settings and read every category as switched off.
    A client is built without being installed, so nothing is patched or sent."""
    client = sentry_sdk.Client(
        dsn="https://public@sentry.invalid/1",
        default_integrations=False,
        auto_enabling_integrations=False,
        data_collection=DATA_COLLECTION,
        max_request_body_size="never",
    )
    try:
        resolved = client.options["data_collection"]
    finally:
        client.close()
    assert resolved["user_info"] is False
    assert resolved["cookies"]["mode"] == "off"
    assert resolved["http_headers"]["request"]["mode"] == "off"
    assert resolved["url_query_params"]["mode"] == "off"
    assert resolved["http_bodies"] == []
    assert resolved["database_query_data"] is False
    assert resolved["stack_frame_variables"] is False


async def test_the_worker_heartbeat_logs_a_line_and_records_the_time(app, db, client, caplog):
    from app.tasks import periodic
    from app.tasks.context import WorkerContext, set_context

    assert periodic.heartbeat.name == "periodic.heartbeat"
    set_context(WorkerContext(db=db, google=app.state.google, storage=app.state.storage))
    try:
        with caplog.at_level("INFO", logger="app.tasks.periodic"):
            await periodic.heartbeat(timestamp=1_800_000_000)
    finally:
        set_context(None)
    assert "worker heartbeat scheduled_for=1800000000" in caplog.text
    # The time it wrote is what the worker's health check reads.
    assert (await client.get("/healthz/worker")).status_code == 200


# --- Public pages about trust ---------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "heading", "is_draft"),
    [
        ("/security", "What we can and cannot access", False),
        ("/privacy", "Privacy policy", False),
        ("/terms", "Terms of service", False),
        ("/contact", "Contact", False),
    ],
)
async def test_trust_pages(client: AsyncClient, path, heading, is_draft):
    response = await client.get(path)
    assert response.status_code == 200
    assert f">{heading}</h1>" in response.text
    assert f'<link rel="canonical" href="http://testserver{path}">' in response.text
    # The owner accepted the legal text as final on 2026-11-29: no draft notice.
    assert ("has not had legal review" in response.text) is is_draft
    # Readable without an account, and cacheable.
    assert "set-cookie" not in response.headers


async def test_security_page_names_exactly_the_scopes_the_app_uses(client: AsyncClient):
    page = (await client.get("/security")).text
    source = "".join(
        path.read_text(encoding="utf-8") for path in Path(google.__file__).parent.glob("*.py")
    )
    used = set(re.findall(r"https://www\.googleapis\.com/auth/[a-z._]+", source))
    shown = set(re.findall(r"https://www\.googleapis\.com/auth/[a-z._]+", page))
    assert used == shown == {SCOPE_DIRECTORY, SCOPE_GMAIL_SETTINGS}


async def test_trust_pages_are_linked_and_listed(client: AsyncClient):
    home = (await client.get("/")).text
    for path in ("/security", "/privacy", "/terms", "/contact"):
        assert f'href="{path}"' in home
    sitemap = (await client.get("/sitemap.xml")).text
    for path in ("/security", "/privacy", "/terms", "/contact"):
        assert f"<loc>http://testserver{path}</loc>" in sitemap


PLACEHOLDER = re.compile(r"\[[A-Z][^\]<>]{3,}\]")  # such as "[State the refund policy.]"


async def test_the_legal_pages_have_nothing_left_to_fill_in(client: AsyncClient):
    """A page that is not marked as a draft must not show a part still to be written."""
    for path in ("/privacy", "/terms", "/contact", "/security"):
        assert PLACEHOLDER.findall((await client.get(path)).text) == [], path
    terms = " ".join((await client.get("/terms")).text.split())
    # The owner's decisions.
    assert "Payments are not refunded" in terms and "a charge made in error" in terms
    assert "is not registered for GST at present" in terms
    assert "at least 30 days before a change of price takes effect" in " ".join(terms.split())
    assert "the courts at Mohali" in terms


async def test_the_privacy_policy_names_the_hosting_region_only_when_it_is_set(
    client: AsyncClient, monkeypatch
):
    page = (await client.get("/privacy")).text
    assert "hosting of the application and its database." in page
    monkeypatch.setattr(get_settings(), "hosting_region", "Singapore")
    page = (await client.get("/privacy")).text
    assert "hosting of the application and its database, in Singapore." in page
    assert "our own database is in Singapore" in page


async def test_the_contact_page_gives_the_address_when_there_is_one(
    client: AsyncClient, monkeypatch
):
    assert "has not been published yet" in (await client.get("/contact")).text
    monkeypatch.setattr(get_settings(), "support_email", "help@footerpilot.example")
    page = (await client.get("/contact")).text
    assert 'href="mailto:help@footerpilot.example"' in page
    assert "has not been published yet" not in page


async def test_error_reporting_is_only_mentioned_when_it_is_on(client: AsyncClient, monkeypatch):
    assert "Sentry" not in (await client.get("/security")).text
    monkeypatch.setattr(get_settings(), "sentry_dsn", "https://public@sentry.invalid/1")
    assert "Sentry" in (await client.get("/security")).text
    assert "Sentry" in (await client.get("/privacy")).text


# --- Stylesheets and scripts always load fresh ------------------------------------------


async def test_pages_link_to_static_files_by_content_hash(client: AsyncClient):
    """A browser keeps a stylesheet for a while without asking again. With the content
    hash in its address, a changed file has a new address and is fetched."""
    page = (await client.get("/")).text
    links = re.findall(r'(?:href|src)="(/static/[^"]+)"', page)
    assert len(links) >= 3
    for link in links:
        assert re.search(r"\?v=[0-9a-f]{12}$", link), link

    # The vendored scripts exist in every checkout (the stylesheet is a build output).
    script = next(link for link in links if "htmx" in link)
    response = await client.get(script)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
    # Asked for without the hash, the same file is not marked as unchanging.
    assert "cache-control" not in (await client.get(script.split("?")[0])).headers
    # A missing file is never marked as cacheable.
    assert "cache-control" not in (await client.get("/static/nothing.css?v=abc")).headers


def test_static_address_changes_with_the_file(tmp_path, monkeypatch):
    from app.web import templating

    monkeypatch.setattr(templating, "STATIC_DIR", tmp_path)
    (tmp_path / "site.css").write_text("a { color: red }", encoding="utf-8")
    first = templating.static_url("site.css")
    assert first == templating.static_url("site.css")
    (tmp_path / "site.css").write_text("a { color: blue; margin: 0 }", encoding="utf-8")
    second = templating.static_url("site.css")
    assert first != second and second.startswith("/static/site.css?v=")
    # Not built yet: a plain address, so the missing file shows up as a 404.
    assert templating.static_url("missing.css") == "/static/missing.css"


# --- Request size ------------------------------------------------------------------------


async def test_an_oversized_upload_is_refused_before_anything_is_read(client: AsyncClient):
    # Nobody is signed in: the refusal comes before the form (and the CSRF token in
    # it) is parsed, so nothing is written to disk.
    body = b"x" * (MAX_REQUEST_BYTES + 1)
    files = {"file": ("huge.png", body, "image/png")}
    response = await client.post("/app/designer/logo", files=files)
    assert response.status_code == 413


async def test_an_upload_with_no_stated_size_is_cut_off_at_the_limit(client: AsyncClient):
    megabyte = 1024 * 1024
    sent = 0

    async def endless_file():
        nonlocal sent
        yield (
            b"--edge\r\n"
            b'Content-Disposition: form-data; name="file"; filename="huge.png"\r\n'
            b"Content-Type: image/png\r\n\r\n"
        )
        while sent < 3 * MAX_REQUEST_BYTES:
            sent += megabyte
            yield b"x" * megabyte

    headers = {"Content-Type": "multipart/form-data; boundary=edge"}
    response = await client.post("/app/designer/logo", content=endless_file(), headers=headers)
    assert response.status_code == 413
    # Reading stopped just past the limit, long before the sender was finished.
    assert sent <= MAX_REQUEST_BYTES + 2 * megabyte


async def test_requests_under_the_limit_are_unaffected(client: AsyncClient):
    # Larger than an accepted image, smaller than the ceiling: it reaches the app,
    # which answers as it always did (here: no CSRF token).
    files = {"file": ("big.png", b"x" * (3 * 1024 * 1024), "image/png")}
    assert (await client.post("/app/designer/logo", files=files)).status_code == 403


async def test_upload_buttons_carry_the_size_limit_for_the_browser_check(
    client: AsyncClient, db, make_owner
):
    headers = sign_in(client, await make_owner("admin@acme.test"))
    await client.post("/app/designer/start", data={"template": "classic"}, headers=headers)
    for path in ("/app/designer", "/app/banner"):
        page = (await client.get(path)).text
        assert 'data-max-bytes="2097152"' in page and "data-upload" in page, path
        assert "/static/js/uploads.js?v=" in page, path
