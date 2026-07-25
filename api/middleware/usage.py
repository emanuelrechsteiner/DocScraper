"""Usage tracking middleware (#25).

Records API usage per request for billing and analytics.
Runs as Starlette middleware — captures every request/response cycle.

Note: This middleware intentionally uses the in-memory ``usage_service``
for performance. Writing every request to PostgreSQL synchronously would
add unacceptable latency to every API call. The ``UsageRepository`` is
used in route handlers where per-key DB writes are explicitly required.
A future improvement could batch-flush these records to the DB
asynchronously (e.g. via ARQ background task).

Fix (usage/key_id mismatch): this middleware previously derived ``key_id``
by slicing the raw bearer token (``auth_header[7:][:16]``) instead of using
the cryptographically verified ``APIKey.key_id`` that ``require_auth``
resolves. That meant usage was recorded under a value the usage router
(which reads by verified ``key_id``) could never match — usage summaries
were effectively always empty — and, since the visible key *prefix* is
public (``APIKeyResponse.prefix``), anyone who knew another user's prefix
could inflate that value's "usage" bucket. The fix reads the verified
``key_id`` that ``get_api_key`` (api/middleware/auth.py) stashes on
``request.state`` after successful verification, and skips recording
entirely for requests that never authenticated.
"""

import logging
import time

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from ..services.usage import usage_service

logger = logging.getLogger(__name__)


class UsageTrackingMiddleware(BaseHTTPMiddleware):
    """Records API usage metrics for every authenticated request.

    Captures: endpoint, method, status code, response time, and the
    verified API key used. Requests that never resolved a verified API key
    (unauthenticated, or authenticated via the separate Clerk/dashboard
    path) are not recorded — there is no key-scoped bucket to attribute
    them to.
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Record usage after each request completes."""
        start = time.monotonic()
        response = await call_next(request)
        elapsed_ms = (time.monotonic() - start) * 1000

        # Skip health checks and docs from usage tracking
        path = request.url.path
        if path in ("/health", "/api/docs", "/api/openapi.json", "/api/redoc"):
            return response

        # Populated by api.middleware.auth.get_api_key ONLY after the raw
        # bearer token has been hashed and matched against an active key in
        # the database — never derived from the raw token itself.
        key_id = getattr(request.state, "verified_api_key_id", None)
        if key_id is None:
            return response

        usage_service.record(
            endpoint=path,
            method=request.method,
            status_code=response.status_code,
            response_time_ms=round(elapsed_ms, 2),
            key_id=key_id,
        )

        return response
