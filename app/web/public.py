"""Public marketing pages and crawler files."""

from xml.sax.saxutils import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

from app.config import get_settings
from app.web.templating import templates

router = APIRouter()

# Paths listed in the sitemap. Add new public, indexable pages here.
SITEMAP_PATHS = ("/", "/email-signature-generator", "/pricing", "/security", "/privacy", "/terms")


@router.get("/", response_class=HTMLResponse)
async def home(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "public/home.html")


def _document(request: Request, name: str, *, draft: bool = False) -> HTMLResponse:
    context = {"draft": draft, "error_reporting": bool(get_settings().sentry_dsn)}
    return templates.TemplateResponse(request, f"public/{name}.html", context)


@router.get("/security", response_class=HTMLResponse)
async def security(request: Request) -> HTMLResponse:
    """What FooterPilot can and cannot access. Keep it in step with the scopes in
    `app/google/real.py` and with what the models store."""
    return _document(request, "security")


# The two legal pages are drafts until the owner has had them reviewed and has
# filled in the parts in [square brackets]. Then set draft=False.
@router.get("/privacy", response_class=HTMLResponse)
async def privacy(request: Request) -> HTMLResponse:
    return _document(request, "privacy", draft=True)


@router.get("/terms", response_class=HTMLResponse)
async def terms(request: Request) -> HTMLResponse:
    return _document(request, "terms", draft=True)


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
