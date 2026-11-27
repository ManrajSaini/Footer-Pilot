"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.billing import build_billing
from app.config import get_settings
from app.db import Database
from app.google import build_gateways
from app.log import configure_logging
from app.observability import init_sentry
from app.storage import build_storage
from app.storage.local import LocalStorage
from app.tasks import procrastinate_app
from app.web import (
    analytics,
    auth,
    banner,
    dashboard,
    deployments,
    designer,
    dev,
    dev_billing,
    employees,
    generator,
    health,
    onboarding,
    public,
    ratelimit,
    tracking,
)
from app.web import (
    billing as billing_pages,
)
from app.web import (
    settings as settings_pages,
)
from app.web.accesslog import AccessLogMiddleware
from app.web.csrf import csrf_protect
from app.web.deps import register_access_handlers
from app.web.errors import register_error_handlers
from app.web.security import SecurityHeadersMiddleware, security_headers
from app.web.templating import STATIC_DIR

SESSION_COOKIE = "fp_session"
MAX_REQUEST_BYTES = 8 * 1024 * 1024
SESSION_MAX_AGE = 14 * 24 * 60 * 60  # seconds


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    init_sentry(settings, "web")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.db = Database(settings.sqlalchemy_url)
        try:
            # Opened here so request handlers can defer background jobs.
            async with procrastinate_app.open_async():
                yield
        finally:
            await app.state.db.dispose()

    app = FastAPI(
        title="FooterPilot",
        lifespan=lifespan,
        dependencies=[Depends(csrf_protect)],
        # A ceiling on every request body, enforced before any form is parsed.
        # Form parsing writes an uploaded file to disk before a route can look at
        # its size, and the CSRF check parses a form even for a visitor who is not
        # signed in; without this, anyone could make the server store an upload of
        # any size. It is well above the largest upload accepted (2 MB), so a file
        # that is a little too big still gets the page's own message.
        max_body_size=MAX_REQUEST_BYTES,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key.get_secret_value(),
        session_cookie=SESSION_COOKIE,
        max_age=SESSION_MAX_AGE,
        same_site="lax",
        https_only=settings.is_production,
    )
    # Added last, so it wraps everything above and every route.
    app.add_middleware(SecurityHeadersMiddleware, headers=security_headers(settings))
    app.add_middleware(AccessLogMiddleware)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    register_error_handlers(app)
    register_access_handlers(app)

    app.state.generator_limiter = ratelimit.RateLimiter(
        generator.PREVIEW_RATE_LIMIT, generator.PREVIEW_RATE_WINDOW
    )
    app.state.sign_in_limiter = ratelimit.RateLimiter(
        auth.SIGN_IN_RATE_LIMIT, auth.SIGN_IN_RATE_WINDOW
    )
    app.state.click_limiter = ratelimit.RateLimiter(
        tracking.CLICK_RATE_LIMIT, tracking.CLICK_RATE_WINDOW
    )

    app.state.google = build_gateways(settings)
    app.state.billing = build_billing(settings)
    app.state.storage = build_storage(settings)
    if isinstance(app.state.storage, LocalStorage):
        # Local storage has no public address of its own, so the app serves the files.
        app.mount("/media", StaticFiles(directory=app.state.storage.root), name="media")
    app.state.oauth_google = auth.build_google_oauth(settings)

    app.include_router(health.router)
    app.include_router(public.router)
    app.include_router(generator.router)
    app.include_router(auth.router)
    app.include_router(onboarding.router)
    app.include_router(dashboard.router)
    app.include_router(employees.router)
    app.include_router(designer.router)
    app.include_router(deployments.router)
    app.include_router(banner.router)
    app.include_router(analytics.router)
    app.include_router(tracking.router)
    app.include_router(settings_pages.router)
    app.include_router(billing_pages.router)
    if settings.billing_mode == "fake":  # refused by Settings when ENV=production
        app.include_router(dev_billing.router)
    if settings.dev_login:  # refused by Settings when ENV=production
        app.include_router(dev.router)
    return app
