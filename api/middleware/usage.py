"""Usage tracking middleware (#25).

Records API usage per request for billing and analytics.
Runs as Starlette middleware — captures every request/response cycle.

Note: This middleware intentionally uses the in-memory/Redis-backed
``usage_service`` for performance. Writing every request to PostgreSQL
synchronously would add unacceptable latency to every API call. The
``UsageRepository`` is used in route handlers where per-key DB writes are
explicitly required. A future improvement could batch-flush these records
to the DB asynchronously (e.g. via ARQ background task).

Fix (usage/key_id mismatch, historical): this middleware previously derived
``key_id`` by slicing the raw bearer token (``auth_header[7:][:16]``)
instead of using the cryptographically verified ``APIKey.key_id`` that
``require_auth`` resolves. Fixed by reading the verified ``key_id`` that
``get_api_key`` (api/middleware/auth.py) stashes on ``request.state``.

Fix 2 (dashboard usage was untracked and unlimited): dashboard-originated
requests (Clerk auth) never set ``verified_api_key_id`` at all — there is no
API key involved — so they were silently skipped by the check above, which
is exactly how a logged-in user could start unlimited scrape jobs via
``POST /dashboard/scrape`` with no cost tracking or limit. Fixed by ALSO
reading ``request.state.billing_identity``, which
``api.middleware.rate_limit.enforce_api_key_rate_limit`` /
``enforce_dashboard_rate_limit`` stash for every request they allow through
(a resolved ``User.user_id`` — the identity actually checked against the
tier limit, per ADR-008/Fix 2, shared across a user's dashboard and every
API key they own).

Dual write: when BOTH identities are available (i.e. a request came in via
an API key, which the dashboard-scoped ``enforce_api_key_rate_limit`` also
tags with the owning user's ``billing_identity``), usage is recorded under
BOTH the API key's own ``key_id`` and the user's ``user_id``. This is a
deliberate bridge, not an oversight — but its justification has narrowed
since the read-path fix (commit 1ffca40): ``api/routers/dashboard/usage.py``
was migrated to read the shared ``user_id`` bucket directly and no longer
needs the per-key write at all. The bridge survives for exactly ONE
remaining reader: ``api/routers/usage.py`` (the API-key-authenticated
surface, outside this fix's file-ownership scope), which still reads
per-key summaries by ``key_id`` and is now the sole surviving consumer of
that bucket — dual-writing keeps that existing, already-tested surface
correct while the ``user_id`` bucket is what ``check_rate_limit``/
``check_overage`` actually enforce against. See
``api/services/usage.py``'s module docstring ("Read-path parity
follow-up") for the full history, including the two user-facing bugs the
read-path fix closed.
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
    verified billing identity (API key and/or resolved user — see module
    docstring). Requests that never resolved any identity (unauthenticated,
    or authenticated but not routed through a tier-limited router) are not
    recorded — there is no bucket to attribute them to.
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
        key_identity = getattr(request.state, "verified_api_key_id", None)
        # Populated by api.middleware.rate_limit's enforcement dependencies
        # ONLY after a successful tier-limit check — see module docstring.
        user_identity = getattr(request.state, "billing_identity", None)

        if key_identity is None and user_identity is None:
            return response

        status_code = response.status_code
        elapsed = round(elapsed_ms, 2)

        if key_identity is not None:
            usage_service.record(
                endpoint=path,
                method=request.method,
                status_code=status_code,
                response_time_ms=elapsed,
                key_id=key_identity,
            )
        if user_identity is not None and user_identity != key_identity:
            usage_service.record(
                endpoint=path,
                method=request.method,
                status_code=status_code,
                response_time_ms=elapsed,
                key_id=user_identity,
            )

        return response
