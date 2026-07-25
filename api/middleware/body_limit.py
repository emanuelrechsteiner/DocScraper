"""Request body size limit middleware (Fix 4 — #hardening).

``api/app.py`` previously registered no size-limit middleware at all: a
large JSON body would be fully buffered and handed to Pydantic validation
(and, for authenticated routes, the auth DB lookup) before anything rejected
it, letting a caller tie up memory/CPU ahead of any real check.

Implemented as a pure ASGI middleware (not ``BaseHTTPMiddleware``) so it can
reject mid-stream: a ``Content-Length`` header is checked immediately
(fastest path, no body read at all), and — since a client is free to omit
or lie about ``Content-Length`` under chunked transfer encoding — every
``receive()`` call the downstream app makes while reading the body is also
counted, aborting as soon as the cumulative byte count exceeds the limit,
before the full body is ever buffered.

The Stripe webhook route gets a separate, larger limit (see
``api.config.Settings.max_webhook_body_bytes``): its payloads can exceed the
general default for events with many line items, and it is checked for
*body size* here independently of the signature verification that happens
downstream in ``api/routers/billing.py`` — an oversized webhook body is
rejected before signature verification is even attempted.
"""

import json
import logging

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..config import settings

logger = logging.getLogger(__name__)

#: Paths that need a distinct (larger) body-size limit than the general
#: default. Keyed on the exact request path (no prefix matching), since the
#: set of overrides is small and explicit is safer than pattern-matching.
_PATH_LIMIT_OVERRIDES: dict[str, int] = {
    "/api/v1/billing/webhooks": settings.max_webhook_body_bytes,
}


def _limit_for_path(path: str) -> int:
    """Return the body-size limit (bytes) that applies to *path*."""
    return _PATH_LIMIT_OVERRIDES.get(path, settings.max_request_body_bytes)


class _BodyTooLarge(Exception):
    """Internal signal raised once the streamed body exceeds its limit."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"Request body exceeds the {limit}-byte limit")
        self.limit = limit


async def _send_413(send: Send, limit: int) -> None:
    """Send a standard 413 JSON response matching the project's envelope."""
    body = json.dumps(
        {
            "detail": {
                "code": "REQUEST_BODY_TOO_LARGE",
                "message": (
                    f"Request body exceeds the maximum allowed size of "
                    f"{limit} bytes."
                ),
            }
        }
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


class BodySizeLimitMiddleware:
    """Pure-ASGI middleware enforcing a maximum request body size.

    Args:
        app: The wrapped ASGI application.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        limit = _limit_for_path(path)

        headers = dict(scope.get("headers") or [])
        declared_length = headers.get(b"content-length")
        if declared_length is not None:
            try:
                declared = int(declared_length)
            except ValueError:
                declared = None
            if declared is not None and declared > limit:
                logger.warning(
                    "Rejecting request (Content-Length=%s > limit=%d) path=%s",
                    declared,
                    limit,
                    path,
                )
                await _send_413(send, limit)
                return

        received_so_far = 0

        async def limited_receive() -> Message:
            nonlocal received_so_far
            message = await receive()
            if message["type"] == "http.request":
                received_so_far += len(message.get("body", b""))
                if received_so_far > limit:
                    raise _BodyTooLarge(limit)
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _BodyTooLarge as exc:
            logger.warning(
                "Rejecting request (streamed body exceeded limit=%d) path=%s",
                exc.limit,
                path,
            )
            await _send_413(send, exc.limit)
