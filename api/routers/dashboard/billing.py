"""Dashboard billing endpoints — subscription status, checkout, portal.

Reuses ``api.services.billing.billing_service`` end-to-end rather than
duplicating Stripe logic; only the request/response shapes differ from the
API-key surface (``api.routers.billing``) to match what the dashboard
actually sends.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import settings
from ...db.models import User
from ...db.repositories import UserRepository
from ...db.session import get_db_session
from ...middleware.clerk_auth import get_dashboard_user
from ...models.dashboard_schemas import (
    DashboardCheckoutRequest,
    DashboardSubscriptionResponse,
)
from ...models.schemas import APIResponse, BillingTier, MetaResponse
from ...services.billing import billing_service

# Router-wide auth: every route on this router requires a valid Clerk
# session, so a future endpoint added here can't accidentally ship
# unauthenticated.
router = APIRouter(tags=["dashboard"], dependencies=[Depends(get_dashboard_user)])


def _resolve_tier_from_price_id(price_id: str) -> BillingTier:
    """Map a Stripe price ID to the billing tier it represents.

    Args:
        price_id: Stripe price ID as sent by the dashboard checkout flow.

    Returns:
        The matching BillingTier.

    Raises:
        HTTPException: 400 if *price_id* matches no configured tier.
    """
    price_map = {
        settings.stripe_price_pro: BillingTier.PRO,
        settings.stripe_price_enterprise: BillingTier.ENTERPRISE,
    }
    price_map.pop("", None)  # unset prices are "", never a valid match
    tier = price_map.get(price_id)
    if tier is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_PRICE_ID",
                "message": f"Unknown price_id: {price_id!r}",
            },
        )
    return tier


@router.get("/subscription", response_model=APIResponse)
async def get_dashboard_subscription(
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get the authenticated dashboard user's subscription status.

    Args:
        user: Clerk-resolved dashboard user.
        db: Injected async database session.

    Returns:
        APIResponse wrapping a DashboardSubscriptionResponse.
    """
    user_repo = UserRepository(db)
    sub_status = await billing_service.get_subscription_status_async(
        user.user_id, user_repo=user_repo
    )

    # Fix 3: prefer the real Stripe status persisted by the webhook handler
    # (api/services/billing.py::_handle_subscription_updated_db). Fall back
    # to the coarse tier-derived active/inactive only for a user who has
    # never had a Stripe subscription event (e.g. still on the free tier).
    #
    # Doc-drift note (2026-07): "never had a Stripe subscription event" is
    # now accurate for genuinely event-less (never-checked-out) users only.
    # Before commit c77cd50, `customer.subscription.created` — the event
    # Stripe fires first, on checkout — was unhandled, so a freshly paying
    # customer's very first event left `user.subscription_status` unset and
    # this fallback fired for them too, despite an active subscription.
    # `.created` now persists through the same `_handle_subscription_updated_db`
    # handler as `.updated` (see DashboardSubscriptionResponse's docstring in
    # api/models/dashboard_schemas.py for the full history), so that
    # misclassification no longer happens.
    status_value = user.subscription_status or (
        "active" if sub_status["is_active"] else "inactive"
    )

    return APIResponse(
        data=DashboardSubscriptionResponse(
            tier=sub_status["tier"],
            status=status_value,
            stripe_customer_id=user.stripe_customer_id,
            current_period_end=user.current_period_end,
            cancel_at_period_end=user.cancel_at_period_end,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.post("/billing/checkout", response_model=APIResponse)
async def create_dashboard_checkout(
    request: DashboardCheckoutRequest,
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Create a Stripe checkout session for a plan upgrade.

    Args:
        request: Stripe price_id identifying the target plan.
        user: Clerk-resolved dashboard user — the checkout session is
            created for this user, never a client-supplied user ID.
        db: Injected async database session.

    Returns:
        APIResponse with checkout URL and session ID.

    Raises:
        HTTPException: 400 if price_id is unrecognized or checkout fails
            (e.g. Stripe not configured).
    """
    tier = _resolve_tier_from_price_id(request.price_id)
    user_repo = UserRepository(db)
    success_url = f"{settings.dashboard_origin}/billing?checkout=success"
    cancel_url = f"{settings.dashboard_origin}/billing?checkout=cancel"

    try:
        result = await billing_service.create_checkout_session_with_repo(
            user_id=user.user_id,
            tier=tier,
            success_url=success_url,
            cancel_url=cancel_url,
            user_repo=user_repo,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "CHECKOUT_ERROR", "message": str(exc)},
        ) from exc

    return APIResponse(
        data=result,
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.post("/billing/portal", response_model=APIResponse)
async def create_dashboard_portal_session(
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Create a Stripe billing-portal session for the dashboard user.

    Args:
        user: Clerk-resolved dashboard user.
        db: Injected async database session.

    Returns:
        APIResponse with the portal URL.

    Raises:
        HTTPException: 400 if the user has no Stripe customer yet, or
            Stripe is not configured.
    """
    user_repo = UserRepository(db)
    return_url = f"{settings.dashboard_origin}/billing"

    try:
        result = await billing_service.create_portal_session_with_repo(
            user_id=user.user_id, return_url=return_url, user_repo=user_repo
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "PORTAL_ERROR", "message": str(exc)},
        ) from exc

    return APIResponse(
        data=result,
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
