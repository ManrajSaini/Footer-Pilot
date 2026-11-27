"""One log line per request: method, path, status and time taken.

Uvicorn's own access log is switched off (see `cli.web`) because it prints the whole
address, query string included. A query string can hold a sign-in code from Google,
the id of the employee whose link was clicked, or what an admin typed into a search
box. None of that belongs in a log, so only the path is written here, and no
client address.
"""

import logging
import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("app.access")

# Not worth a line each: files, and the host's health check every few seconds.
QUIET_PREFIXES = ("/static/", "/media/", "/healthz")


class AccessLogMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(QUIET_PREFIXES):
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status = 500  # what the server answers if the app fails without responding

        async def send_and_note(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_note)
        finally:
            logger.info(
                "%s %s %s %dms",
                scope["method"],
                scope["path"],  # never the query string
                status,
                (time.perf_counter() - started) * 1000,
            )
