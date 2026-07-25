"""Billing router — Stripe checkout and webhooks (#27, #28)."""

import logging
import uuid

# Top-level import is safe here: we only reference
# `stripe.SignatureVerificationError` as an exception type below (Fix 4) —
# no API key or network call is involved, unlike
# `billing_service._get_stripe()`'s lazy import.
import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import APIKey
from ..db.repositories import UserRepository
from ..db.session import get_db_session
from ..middleware.auth import require_auth
from ..models.schemas import (
    APIResponse,
    CheckoutRequest,
    MetaResponse,
)
from ..services.billing import billing_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["billing"])


@router.get("/plans", response_model=APIResponse)
async def list_plans() -> APIResponse:
    """List all available billing plans (#26).

    Deliberately left UNAUTHENTICATED: this is public pricing information
    (no user-specific or sensitive data), needed by prospective, not-yet-
    registered customers browsing plans before signing up.

    Returns:
        APIResponse with plan details for each tier.
    """
    plans = billing_service.get_plans()
    return APIResponse(
        data=[
            {
                "tier": p["tier"].value,
                "name": p["name"],
                "description": p["description"],
                "requests_per_hour": p["requests_per_hour"],
                "max_pages_per_request": p["max_pages_per_request"],
                "max_concurrent_jobs": p["max_concurrent_jobs"],
                "price_monthly_cents": p["price_monthly_cents"],
                # Fix 5: now live-resolved from settings by
                # billing_service.get_plans() rather than always None.
                "stripe_price_id": p["stripe_price_id"],
            }
            for p in plans
        ],
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.post("/checkout", response_model=APIResponse)
async def create_checkout(
    request: CheckoutRequest,
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Create a Stripe checkout session for plan upgrade (#27).

    Args:
        request: Target tier and redirect URLs.
        key: Authenticated API key — the checkout session is created for
            this key's owning user, never a client-supplied user ID.
        db: Injected async database session.

    Returns:
        APIResponse with checkout URL and session ID.

    Raises:
        HTTPException: 400 if configuration or validation error.
    """
    user_repo = UserRepository(db)
    try:
        result = await billing_service.create_checkout_session_with_repo(
            user_id=key.user_id,
            tier=request.tier,
            success_url=str(request.success_url),
            cancel_url=str(request.cancel_url),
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


@router.post("/webhooks")
async def stripe_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    """Handle incoming Stripe webhook events (#28).

    Deliberately left UNAUTHENTICATED (no ``require_auth`` dependency):
    Stripe calls this endpoint server-to-server and cannot present one of
    our API keys. Its protection is the Stripe webhook SIGNATURE check
    below (``stripe-signature`` header verified against
    ``PARSIFY_STRIPE_WEBHOOK_SECRET``), not caller identity.

    Verifies the webhook signature and processes the event.

    Fix 4: the raw exception text from the Stripe SDK is never returned to
    the (unauthenticated) caller — an attacker sending a malformed payload
    could otherwise use the error message to fingerprint internal library
    or version details. Every branch logs the real error server-side (with
    the request ID for correlation) and returns a fixed, generic message.
    Three cases are distinguished:

    * Our own pre-flight validation failure (e.g. webhook secret not
      configured server-side) — a legitimate 400, message is ours to begin
      with.
    * An invalid/unverifiable Stripe signature — a legitimate 400 (the
      caller sent bad input), but with a fixed generic message rather than
      the raw SDK exception text.
    * Any other unexpected failure (a bug in our own event handler, a
      transient DB error, etc.) — not the caller's fault; a 500, also with
      a fixed generic message.

    Args:
        request: Raw HTTP request containing the Stripe event payload.
        db: Injected async database session.

    Returns:
        Acknowledgement dict.

    Raises:
        HTTPException: 400 if the request is invalid (missing config,
            unverifiable signature). 500 if event processing fails
            unexpectedly after signature verification succeeded.
    """
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    request_id = getattr(request.state, "request_id", "unknown")

    user_repo = UserRepository(db)
    try:
        result = await billing_service.handle_webhook_event_with_repo(
            payload, signature, user_repo=user_repo
        )
    except ValueError as exc:
        logger.warning(
            "Stripe webhook rejected (request_id=%s): %s", request_id, exc
        )
        raise HTTPException(
            status_code=400,
            detail={"code": "WEBHOOK_ERROR", "message": str(exc)},
        ) from exc
    except stripe.SignatureVerificationError as exc:
        logger.warning(
            "Stripe webhook signature verification failed (request_id=%s): %s",
            request_id,
            exc,
        )
        raise HTTPException(
            status_code=400,
            detail={
                "code": "WEBHOOK_SIGNATURE_INVALID",
                "message": "Webhook signature verification failed.",
            },
        ) from exc
    except Exception as exc:
        logger.error(
            "Unexpected error processing Stripe webhook (request_id=%s): %s",
            request_id,
            exc,
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail={
                "code": "WEBHOOK_PROCESSING_ERROR",
                "message": (
                    "An internal error occurred while processing the webhook."
                ),
            },
        ) from exc

    return {"status": "ok", "event_type": result["event_type"]}


@router.get("/subscription", response_model=APIResponse)
async def get_subscription(
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get current subscription status (#27).

    Args:
        key: Authenticated API key — status is returned for this key's
            owning user, never a client-supplied user ID.
        db: Injected async database session.

    Returns:
        APIResponse with subscription details.

    Raises:
        HTTPException: 404 if user not found.
    """
    user_repo = UserRepository(db)
    try:
        status = await billing_service.get_subscription_status_async(
            key.user_id, user_repo=user_repo
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "USER_NOT_FOUND", "message": str(exc)},
        ) from exc

    return APIResponse(
        data=status,
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
