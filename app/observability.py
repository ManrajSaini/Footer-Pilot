"""Error reporting to Sentry. Off unless SENTRY_DSN is set.

An error report carries the stack trace and the log lines that led up to it, and
nothing about the people involved: no cookies, headers, query strings, request
bodies, local variables or database values. Those could hold a session, a
sign-in code from Google, a signature's HTML or a customer's payment details.
"""

import logging

from app.config import Settings

logger = logging.getLogger(__name__)

# What the SDK may attach to a report on its own. Everything that could carry
# personal or secret data is switched off.
DATA_COLLECTION = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {"request": {"mode": "off"}},
    "url_query_params": {"mode": "off"},
    "http_bodies": [],
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
}


def init_sentry(settings: Settings, component: str) -> bool:
    """Start error reporting for this process ("web" or "worker").

    Unhandled errors are reported, and so is anything logged at ERROR level, which
    covers a background job that failed. Returns whether reporting is on.
    """
    if not settings.sentry_dsn:
        return False
    import sentry_sdk

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.env,
        data_collection=DATA_COLLECTION,
        max_request_body_size="never",
    )
    sentry_sdk.get_global_scope().set_tag("component", component)
    logger.info("error reporting enabled component=%s", component)
    return True
