"""Dashboard usage endpoints — GET /usage, GET /usage/daily.

Reuses ``api.services.usage.usage_service`` (the same Redis-backed service
the API-key-authenticated ``/api/v1/usage`` router reads) rather than
duplicating tracking/aggregation logic.

Fix (read/enforcement parity, 2026-07): this router previously aggregated
usage across the user's active API keys — ``usage_service.get_summary``
summed *per key*, with ``rate_limit.limit`` scaled by the active-key count
(``per_key_limit * len(active_keys)``). That matched a per-API-key
enforcement model that no longer exists: ``api.middleware.rate_limit`` now
enforces a single hourly bucket keyed by ``User.user_id`` (ADR-008 — the
dashboard/Clerk surface and every API key a user owns resolve to, and draw
from, the SAME quota; see that module's and ``api.services.usage``'s
docstrings). The old per-key-summed read produced two concrete, user-facing
bugs:

1. A user who works exclusively through the dashboard (Clerk session, no
   API key at all) always saw an all-zero usage summary — there was no key
   to aggregate over — despite being genuinely rate-limited. They could hit
   a 429 while the dashboard insisted they had used nothing.
2. For a user WITH one or more active keys, the displayed limit
   (``per_key_limit * active_key_count``) was strictly larger than the
   limit actually enforced (a single per-key_limit bucket), so the
   dashboard could show e.g. "80 / 2000 used" while the caller was already
   blocked at the real 100/hour ceiling.

Reading directly off the ``user.user_id`` bucket — the same identity
``enforce_dashboard_rate_limit``/``enforce_api_key_rate_limit`` check and
``UsageTrackingMiddleware`` records under (see that middleware's
docstring for the dual-write bridge to the legacy per-key bucket, which
still backs the untouched ``api/routers/usage.py`` endpoint) — makes the
displayed numbers agree with what is enforced, by construction.
"""

import uuid
from typing import cast

from fastapi import APIRouter, Depends, Query

from ...db.models import User
from ...middleware.clerk_auth import get_dashboard_user
from ...models.dashboard_schemas import (
    DashboardDailyUsageEntry,
    DashboardUsageSummaryResponse,
    RateLimitInfo,
)
from ...models.schemas import APIResponse, BillingTier, MetaResponse
from ...services.usage import usage_service

# Router-wide auth: every route on this router requires a valid Clerk
# session, so a future endpoint added here can't accidentally ship
# unauthenticated.
router = APIRouter(tags=["dashboard"], dependencies=[Depends(get_dashboard_user)])


@router.get("/usage", response_model=APIResponse)
async def get_dashboard_usage_summary(
    user: User = Depends(get_dashboard_user),
) -> APIResponse:
    """Get the current-hour usage summary for the dashboard user.

    Args:
        user: Clerk-resolved dashboard user.

    Returns:
        APIResponse wrapping a DashboardUsageSummaryResponse, read straight
        from the single ``user.user_id``-keyed bucket that
        ``api.middleware.rate_limit`` actually enforces against (see module
        docstring) — no aggregation across API keys.
    """
    tier = BillingTier(user.tier)
    summary = usage_service.get_summary(user.user_id, tier)
    today = usage_service.get_daily_breakdown(user.user_id, days=1)
    total_errors = cast(int, today[0]["errors"]) if today else 0

    total_requests = cast(int, summary["total_requests"])
    limit = cast(int, summary["requests_limit"])
    remaining = max(0, limit - total_requests)

    return APIResponse(
        data=DashboardUsageSummaryResponse(
            total_requests=total_requests,
            total_pages=cast(int, summary["pages_scraped"]),
            total_errors=total_errors,
            rate_limit=RateLimitInfo(
                limit=limit, used=total_requests, remaining=remaining
            ),
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.get("/usage/daily", response_model=APIResponse)
async def get_dashboard_daily_usage(
    user: User = Depends(get_dashboard_user),
    days: int = Query(default=30, ge=1, le=90, description="Number of days"),
) -> APIResponse:
    """Get a daily usage breakdown for the dashboard user.

    Args:
        user: Clerk-resolved dashboard user.
        days: Number of days to return.

    Returns:
        APIResponse wrapping a list of DashboardDailyUsageEntry, one per
        day, read from the same ``user.user_id`` bucket as ``GET /usage``
        (see module docstring). A user with no recorded activity yet sees
        zero-valued entries for every day —
        ``UsageService.get_daily_breakdown`` already zero-fills days with no
        recorded stats, so no separate empty-state branch is needed here.
    """
    breakdown = usage_service.get_daily_breakdown(user.user_id, days)
    entries = [
        DashboardDailyUsageEntry(
            date=cast(str, day["date"]),
            request_count=cast(int, day["request_count"]),
            pages_scraped=cast(int, day["pages_scraped"]),
            errors=cast(int, day["errors"]),
        )
        for day in breakdown
    ]

    return APIResponse(
        data=[entry.model_dump(mode="json") for entry in entries],
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
