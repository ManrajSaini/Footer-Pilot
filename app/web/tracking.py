"""The public address behind every counted link in a signature.

    GET /c/<token>?e=<employee short id>

Records the click and sends the visitor on. Anyone on the internet can call this, so
it does as little as possible: no session, no cookies, and the destination comes only
from the stored link, never from the request.
"""

import logging
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.services import links as link_service
from app.services.links import TOKEN_LENGTH
from app.web import ratelimit

router = APIRouter()
logger = logging.getLogger(__name__)

CLICK_RATE_LIMIT = 120  # recorded clicks per client IP ...
CLICK_RATE_WINDOW = 60  # ... per this many seconds

_TOKEN = re.compile(rf"[A-Za-z0-9]{{{TOKEN_LENGTH}}}")
_SHORT_ID = re.compile(r"[A-Za-z0-9_-]{1,16}")

_HEADERS = {
    # Each click must reach us: a cached redirect would not be counted.
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
    # The destination has no need to learn the tracking address.
    "Referrer-Policy": "no-referrer",
}


@router.api_route("/c/{token}", methods=["GET", "HEAD"], include_in_schema=False)
async def click(
    request: Request,
    token: str,
    e: str = "",
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    if not _TOKEN.fullmatch(token):
        raise HTTPException(status_code=404)

    # Where the link leads is settled first. Counting comes second and can never
    # stand in the way: a link in an email must always open.
    target = await link_service.destination(session, token)
    if target is None:
        raise HTTPException(status_code=404)

    # Not counted: link checkers (they ask with HEAD), and a caller over the limit,
    # so that one address cannot inflate the counts or fill the table.
    within_limit = ratelimit.allowed(request.app.state.click_limiter, request)
    if request.method != "HEAD" and within_limit:
        try:
            await link_service.record_click(
                session,
                token,
                e if _SHORT_ID.fullmatch(e) else None,
                request.headers.get("user-agent"),
            )
        except Exception:
            logger.exception("click not recorded")
            await session.rollback()
    return RedirectResponse(target, status_code=302, headers=_HEADERS)
