"""Dashboard usage endpoints — GET /usage, GET /usage/daily.

Reuses ``api.services.usage.usage_service`` (the same in-memory service the
API-key-authenticated ``/api/v1/usage`` router reads) rather than
duplicating tracking/aggregation logic. The only new logic here is
aggregating across all of a dashboard user's active API keys, since usage
is tracked per key, not per user.
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import cast

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import APIKey, User
from ...db.repositories import APIKeyRepository
from ...db.session import get_db_session
from ...middleware.clerk_auth import get_dashboard_user
from ...models.dashboard_schemas import (
    DashboardDailyUsageEntry,
    DashboardUsageSummaryResponse,
    RateLimitInfo,
)
from ...models.schemas import APIResponse, BillingTier, MetaResponse
from ...services.usage import TIER_LIMITS, usage_service

# Router-wide auth: every route on this router requires a valid Clerk
# session, so a future endpoint added here can't accidentally ship
# unauthenticated.
router = APIRouter(tags=["dashboard"], dependencies=[Depends(get_dashboard_user)])


async def _active_keys_for(user: User, db: AsyncSession) -> list[APIKey]:
    """Return the user's currently-active API keys.

    Args:
        user: Clerk-resolved dashboard user.
        db: Injected async database session.

    Returns:
        List of active ``APIKey`` ORM objects (may be empty for a user who
        has not created a key yet).
    """
    key_repo = APIKeyRepository(db)
    keys = await key_repo.list_for_user(user.user_id)
    return [k for k in keys if k.is_active]


def _empty_daily_breakdown(days: int) -> list[DashboardDailyUsageEntry]:
    """Zero-filled daily usage scaffold, matching UsageService's date format.

    Used when a user has no active API key yet — there is genuinely no
    usage to report, but the dashboard still expects one entry per day.

    Args:
        days: Number of most-recent calendar days to generate.

    Returns:
        List of zero-valued daily usage entries, most recent day first.
    """
    now = datetime.now(timezone.utc)
    return [
        DashboardDailyUsageEntry(
            date=(now - timedelta(days=i)).strftime("%Y-%m-%d"),
            request_count=0,
            pages_scraped=0,
            errors=0,
        )
        for i in range(days)
    ]


def _sum_daily(
    breakdowns: list[list[dict[str, object]]],
) -> list[DashboardDailyUsageEntry]:
    """Sum same-day entries across multiple per-key daily breakdowns.

    Args:
        breakdowns: One daily-breakdown list per active key, each as
            returned by ``UsageService.get_daily_breakdown``. Every list has
            the same length and date ordering (same ``days`` value), so
            entries at the same index share a date.

    Returns:
        A single combined list of typed daily usage entries.
    """
    combined: list[DashboardDailyUsageEntry] = []
    for entries in zip(*breakdowns):
        combined.append(
            DashboardDailyUsageEntry(
                date=cast(str, entries[0]["date"]),
                request_count=sum(cast(int, e["request_count"]) for e in entries),
                pages_scraped=sum(cast(int, e["pages_scraped"]) for e in entries),
                errors=sum(cast(int, e["errors"]) for e in entries),
            )
        )
    return combined


@router.get("/usage", response_model=APIResponse)
async def get_dashboard_usage_summary(
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get an aggregated current-hour usage summary for the dashboard user.

    Args:
        user: Clerk-resolved dashboard user.
        db: Injected async database session.

    Returns:
        APIResponse wrapping a DashboardUsageSummaryResponse, summed across
        all of the user's active API keys (see the model docstring for the
        aggregation rationale).
    """
    tier = BillingTier(user.tier)
    active_keys = await _active_keys_for(user, db)

    total_requests = 0
    total_pages = 0
    total_errors = 0
    for key in active_keys:
        summary = usage_service.get_summary(key.key_id, tier)
        total_requests += cast(int, summary["total_requests"])
        total_pages += cast(int, summary["pages_scraped"])
        today = usage_service.get_daily_breakdown(key.key_id, days=1)
        total_errors += cast(int, today[0]["errors"]) if today else 0

    per_key_limit = TIER_LIMITS[tier]["requests_per_hour"]
    limit = per_key_limit * max(len(active_keys), 1)
    remaining = max(0, limit - total_requests)

    return APIResponse(
        data=DashboardUsageSummaryResponse(
            total_requests=total_requests,
            total_pages=total_pages,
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
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get a daily usage breakdown, summed across the user's active keys.

    Args:
        user: Clerk-resolved dashboard user.
        days: Number of days to return.
        db: Injected async database session.

    Returns:
        APIResponse wrapping a list of DashboardDailyUsageEntry, one per day.
    """
    active_keys = await _active_keys_for(user, db)

    if not active_keys:
        combined = _empty_daily_breakdown(days)
    else:
        per_key = [
            usage_service.get_daily_breakdown(key.key_id, days) for key in active_keys
        ]
        combined = _sum_daily(per_key)

    return APIResponse(
        data=[entry.model_dump(mode="json") for entry in combined],
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
