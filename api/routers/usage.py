"""Usage dashboard router — usage stats endpoints (#29)."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import APIKey
from ..db.repositories import APIKeyRepository, UserRepository
from ..db.session import get_db_session
from ..middleware.auth import require_auth
from ..middleware.rate_limit import enforce_api_key_rate_limit
from ..models.schemas import APIResponse, BillingTier, MetaResponse
from ..services.usage import usage_service

# Router-wide auth: every route on this router requires a valid API key, so a
# future endpoint added here can't accidentally ship unauthenticated. Fix 1:
# also router-wide tier rate limiting (api/middleware/rate_limit.py) — this
# endpoint is cheap, but it is still an authenticated route that should not
# be exempt from the same limit as everything else.
router = APIRouter(
    prefix="/usage",
    tags=["usage"],
    dependencies=[Depends(require_auth), Depends(enforce_api_key_rate_limit)],
)


async def _resolve_effective_key_id(
    key: APIKey, requested_key_id: str | None, db: AsyncSession
) -> str:
    """Resolve which key's usage to report, enforcing ownership.

    Args:
        key: The authenticated caller's API key.
        requested_key_id: Optional specific key ID the caller asked about.
        db: Injected async database session.

    Returns:
        The key ID whose usage should be reported — either the caller's own
        key, or *requested_key_id* if it is also owned by the caller.

    Raises:
        HTTPException: 404 if *requested_key_id* does not belong to the
            authenticated caller (reported as "not found", not 403, so this
            endpoint can't be used to probe for other users' key IDs).
    """
    if requested_key_id is None or requested_key_id == key.key_id:
        return key.key_id

    key_repo = APIKeyRepository(db)
    owned_keys = await key_repo.list_for_user(key.user_id)
    if requested_key_id not in {k.key_id for k in owned_keys}:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "KEY_NOT_FOUND",
                "message": f"Key {requested_key_id} not found or not owned by user",
            },
        )
    return requested_key_id


@router.get("", response_model=APIResponse)
async def get_usage_summary(
    key: APIKey = Depends(require_auth),
    key_id: str | None = Query(
        default=None, description="Specific key ID (must be owned by the caller)"
    ),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get usage summary for the current billing period (#29).

    Args:
        key: Authenticated API key — identifies the caller and, by default,
            the key whose usage is reported.
        key_id: Optional specific key to check; must belong to the caller.
        db: Injected async database session.

    Returns:
        APIResponse with usage summary and overage status.

    Raises:
        HTTPException: 404 if *key_id* is supplied but not owned by the
            caller.
    """
    user_repo = UserRepository(db)
    user = await user_repo.get_by_user_id(key.user_id)
    tier = BillingTier(user.tier) if user else BillingTier.FREE

    effective_key_id = await _resolve_effective_key_id(key, key_id, db)
    summary = usage_service.get_summary(effective_key_id, tier)
    overage = usage_service.check_overage(effective_key_id, tier)

    return APIResponse(
        data={**summary, "overage": overage},
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.get("/daily", response_model=APIResponse)
async def get_daily_usage(
    key: APIKey = Depends(require_auth),
    key_id: str | None = Query(
        default=None, description="Specific key ID (must be owned by the caller)"
    ),
    days: int = Query(default=30, ge=1, le=90, description="Number of days"),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get daily usage breakdown (#29).

    Args:
        key: Authenticated API key — identifies the caller and, by default,
            the key whose usage is reported.
        key_id: Optional specific key to check; must belong to the caller.
        days: Number of days to return.
        db: Injected async database session.

    Returns:
        APIResponse with daily usage entries.

    Raises:
        HTTPException: 404 if *key_id* is supplied but not owned by the
            caller.
    """
    effective_key_id = await _resolve_effective_key_id(key, key_id, db)
    breakdown = usage_service.get_daily_breakdown(effective_key_id, days)

    return APIResponse(
        data=breakdown,
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
