"""Jinja environment for pages and HTMX partials (not for signature rendering)."""

import hashlib
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from app.config import get_settings
from app.services.images import MAX_UPLOAD_BYTES
from app.web.csrf import get_csrf_token

APP_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = APP_DIR / "templates"
STATIC_DIR = APP_DIR / "static"


def _template_globals(request: Request) -> dict[str, Any]:
    # A callable, so the session cookie is only set on pages that actually use it.
    return {
        "csrf_token": lambda: get_csrf_token(request),
        "marketing_base_url": get_settings().marketing_base_url,
        "support_email": get_settings().support_email,
    }


@lru_cache(maxsize=256)
def _fingerprint(path: Path, modified_ns: int, size: int) -> str:
    """A short hash of a file's content. The other two arguments only make the cache
    notice when the file has changed."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def static_url(path: str) -> str:
    """The address of a file under /static, with its content hash as `?v=`.

    A browser keeps stylesheets and scripts for a while without asking again. With
    the hash in the address, a file that changed has a new address, so nobody is
    left with an old stylesheet after a deploy (or after rebuilding the CSS).
    """
    file = STATIC_DIR / path
    try:
        stat = file.stat()
    except OSError:
        return f"/static/{path}"  # not built yet: the 404 says so
    return f"/static/{path}?v={_fingerprint(file, stat.st_mtime_ns, stat.st_size)}"


def timeago(value: datetime | None, now: datetime | None = None) -> str:
    """A past moment in words: "just now", "5 minutes ago", "3 hours ago", then a date."""
    if value is None:
        return "never"
    seconds = ((now or datetime.now(UTC)) - value).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        minutes = int(seconds // 60)
        return f"{minutes} minute{'' if minutes == 1 else 's'} ago"
    if seconds < 86400:
        hours = int(seconds // 3600)
        return f"{hours} hour{'' if hours == 1 else 's'} ago"
    return value.strftime("on %d %b %Y")


templates = Jinja2Templates(directory=TEMPLATES_DIR, context_processors=[_template_globals])
templates.env.filters["timeago"] = timeago
templates.env.globals["static_url"] = static_url
templates.env.globals["max_upload_bytes"] = MAX_UPLOAD_BYTES


def local_date(value: datetime | None) -> Markup:
    """A date the page shows in the viewer's own time zone (see static/js/localdates.js).

    The text is the UTC date, which stays if the script does not run.
    """
    if value is None:
        return Markup("")
    moment = value.astimezone(UTC)
    # `format` escapes its arguments, so the result is safe whatever they hold.
    return Markup('<time datetime="{}" data-local-date>{}</time>').format(
        moment.isoformat(), f"{moment:%d %b %Y}"
    )


templates.env.filters["local_date"] = local_date
