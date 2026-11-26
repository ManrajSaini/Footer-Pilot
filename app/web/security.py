"""Security headers sent with every response.

The Content-Security-Policy is the main one. It lets a page load scripts only from
this app and from Razorpay (the payment window), so text that somehow reached a page
unescaped could not load code from anywhere else, and inline scripts never run.

Two allowances are deliberate:

- `'unsafe-eval'` for scripts. Alpine.js and HTMX turn the expressions written in
  the templates' own attributes (`x-data`, `@click`, `hx-trigger` filters) into
  functions. Inline `<script>` blocks and `on...` attributes stay blocked.
- `'unsafe-inline'` for styles. A signature is laid out with inline styles, and its
  preview frames inherit this policy.
"""

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings

HSTS = "max-age=31536000; includeSubDomains"
# Pages that show an organisation's data must not be kept by the browser or a proxy.
PRIVATE_PREFIXES = ("/app", "/auth", "/dev")
RAZORPAY = "https://*.razorpay.com"
# For /static files asked for with a content hash (see `static_url` in templating.py):
# that address never serves anything else, so it can be kept for a year.
IMMUTABLE = "public, max-age=31536000, immutable"


def content_security_policy(settings: Settings) -> str:
    # Images in a signature can sit anywhere (the public generator takes any image
    # address). Plain http is allowed only in development, where this app itself
    # may be served without TLS on another port or host.
    images = "'self' data: https:" + ("" if settings.is_production else " http:")
    directives = {
        "default-src": "'self'",
        "script-src": f"'self' 'unsafe-eval' {RAZORPAY}",
        "style-src": "'self' 'unsafe-inline'",
        "img-src": images,
        "font-src": "'self' data:",
        "connect-src": f"'self' {RAZORPAY}",
        "frame-src": f"'self' {RAZORPAY}",
        "form-action": f"'self' {RAZORPAY}",
        "base-uri": "'self'",
        "object-src": "'none'",
        "frame-ancestors": "'none'",
    }
    return "; ".join(f"{name} {value}" for name, value in directives.items())


def security_headers(settings: Settings) -> dict[str, str]:
    headers = {
        "Content-Security-Policy": content_security_policy(settings),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "geolocation=(), microphone=()",
    }
    if settings.is_production:
        headers["Strict-Transport-Security"] = HSTS
    return headers


class SecurityHeadersMiddleware:
    """Adds the headers above to every response that has not set its own value."""

    def __init__(self, app: ASGIApp, headers: dict[str, str]) -> None:
        self.app = app
        self.headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        private = scope["path"].startswith(PRIVATE_PREFIXES)
        versioned = scope["path"].startswith("/static/") and scope["query_string"].startswith(b"v=")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in self.headers.items():
                    headers.setdefault(name, value)
                if private:
                    headers.setdefault("Cache-Control", "no-store")
                elif versioned and message["status"] == 200:
                    headers.setdefault("Cache-Control", IMMUTABLE)
            await send(message)

        await self.app(scope, receive, send_with_headers)
