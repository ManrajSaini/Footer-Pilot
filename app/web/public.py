"""Public marketing pages and crawler files."""

from xml.sax.saxutils import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

from app.config import get_settings
from app.web.templating import templates

router = APIRouter()

# Paths listed in the sitemap. Add new public, indexable pages here.
SITEMAP_PATHS = (
    "/",
    "/email-signature-generator",
    "/pricing",
    "/security",
    "/privacy",
    "/terms",
    "/contact",
)


@router.get("/", response_class=HTMLResponse)
async def home(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "public/home.html")


def _document(request: Request, name: str, *, draft: bool = False) -> HTMLResponse:
    settings = get_settings()
    context = {
        "draft": draft,
        "error_reporting": bool(settings.sentry_dsn),
        # Where the database is, as the privacy policy states it. Empty: not stated.
        "hosting_region": settings.hosting_region,
    }
    return templates.TemplateResponse(request, f"public/{name}.html", context)


@router.get("/security", response_class=HTMLResponse)
async def security(request: Request) -> HTMLResponse:
    """What FooterPilot can and cannot access. Keep it in step with the scopes in
    `app/google/real.py` and with what the models store."""
    return _document(request, "security")


# The owner accepted the two legal pages as final on 2026-11-29. Pass draft=True
# to show a notice on one that is being rewritten.
@router.get("/privacy", response_class=HTMLResponse)
async def privacy(request: Request) -> HTMLResponse:
    return _document(request, "privacy")


@router.get("/terms", response_class=HTMLResponse)
async def terms(request: Request) -> HTMLResponse:
    return _document(request, "terms")


@router.get("/contact", response_class=HTMLResponse)
async def contact(request: Request) -> HTMLResponse:
    return _document(request, "contact")


@router.get("/robots.txt", include_in_schema=False)
async def robots() -> PlainTextResponse:
    base = get_settings().marketing_base_url
    private = ("/app/", "/auth/", "/dev/", "/generator/", "/webhooks/", "/c/")
    lines = [
        "User-agent: *",
        "Allow: /",
        *(f"Disallow: {path}" for path in private),
        f"Sitemap: {base}/sitemap.xml",
    ]
    return PlainTextResponse("\n".join(lines) + "\n")


@router.get("/sitemap.xml", include_in_schema=False)
async def sitemap() -> Response:
    base = get_settings().marketing_base_url
    urls = "".join(f"<url><loc>{escape(base + path)}</loc></url>" for path in SITEMAP_PATHS)
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    )
    return Response(body, media_type="application/xml")
