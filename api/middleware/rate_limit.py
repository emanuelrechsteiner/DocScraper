"""Tier-based rate limiting for the API-key and dashboard surfaces (#24).

Fix 1 (2026-07 hardening): this module previously configured a slowapi
``Limiter`` with a single global ``default_limits=[settings.rate_limit_free]``
keyed on the *raw, unverified* ``Authorization`` header value
(``_get_key_from_request``). Two separate problems, both now fixed:

* It was never actually enforced. slowapi's ``default_limits`` only takes
  effect via ``SlowAPIMiddleware`` or a per-route ``@limiter.limit(...)``
  decorator — neither was ever wired into ``api/app.py`` or any router
  (verified against slowapi 0.1.9's source: ``Limiter.__init__`` merely
  *records* the configured limits; nothing calls
  ``Limiter._check_request_limit`` without one of those two integration
  points). So every request was unlimited regardless of tier, and the
  Pro/Enterprise limits (``settings.rate_limit_pro/enterprise``) were never
  read by any code path at all.
* Even if it had been wired up, keying on the raw header value meant an
  unauthenticated caller could reset their own bucket on every request by
  sending a different made-up Bearer value each time — the "bucket" was
  keyed on data the caller fully controls, not on a verified identity.

This module now exposes two FastAPI **dependencies** —
``enforce_api_key_rate_limit`` and ``enforce_dashboard_rate_limit`` — added
to the router-level ``dependencies=[...]`` list of every tier-limited router
(see api/routers/{scrape,process,jobs,usage}.py and
api/routers/dashboard/__init__.py). Both funnel into the same tier-aware
check against ``api.services.usage.usage_service.check_rate_limit``, keyed
on the *verified* ``User.user_id`` (never a client-supplied or raw header
value) — see that module's docstring for the Redis-backed, fail-loud-safe
counting behind it, and the accompanying fix report ("Fix 2") for why the
identity is the shared ``user_id`` rather than a per-API-key bucket.
"""

import logging

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import APIKey, User
from ..db.repositories import UserRepository
from ..db.session import get_db_session
from ..middleware.auth import require_auth
from ..middleware.clerk_auth import get_dashboard_user
from ..models.schemas import BillingTier
from ..services.usage import usage_service

logger = logging.getLogger(__name__)


def _raise_rate_limited(tier: BillingTier) -> None:
    """Raise the standard 429 response, including ``Retry-After``.

    Args:
        tier: The caller's billing tier (used only for the error message).

    Raises:
        HTTPException: Always — 429 with a ``Retry-After`` header giving the
            number of seconds until the current hourly window resets.
    """
    retry_after = usage_service.seconds_until_reset()
    raise HTTPException(
        status_code=429,
        detail={
            "code": "RATE_LIMIT_EXCEEDED",
            "message": (
                f"Hourly request limit for the '{tier.value}' tier has been "
                f"exceeded. Retry in {retry_after} seconds, or upgrade your "
                "plan for a higher limit."
            ),
        },
        headers={"Retry-After": str(retry_after)},
    )


def _enforce(request: Request, identity: str, tier: BillingTier) -> None:
    """Check *identity*'s tier limit; raise 429 if exceeded, else allow.

    On success, stashes the resolved identity on ``request.state`` so
    ``api.middleware.usage.UsageTrackingMiddleware`` records this request's
    usage under the same bucket that was just checked (previously, checking
    and recording usage could disagree on identity — see that module's
    docstring for the historical key_id/user_id mismatch this pattern
    guards against by construction).

    Args:
        request: The current request.
        identity: Verified billing identity (a ``User.user_id``).
        tier: The identity's resolved billing tier.

    Raises:
        HTTPException: 429 if the identity is at or over its tier's hourly
            request limit.
    """
    allowed, remaining = usage_service.check_rate_limit(identity, tier)
    if not allowed:
        logger.warning(
            "Rate limit exceeded: identity=%s tier=%s remaining=%d",
            identity,
            tier.value,
            remaining,
        )
        _raise_rate_limited(tier)

    request.state.billing_identity = identity
    request.state.billing_tier = tier.value


async def enforce_api_key_rate_limit(
    request: Request,
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> None:
    """Enforce the tier-based hourly rate limit for the API-key surface.

    Add to a router's ``dependencies=[...]`` list (alongside
    ``Depends(require_auth)``) to protect every route on that router.

    Args:
        request: The current request.
        key: The verified API key (resolves the caller's identity).
        db: Injected async database session, used to look up the owning
            user's billing tier.

    Raises:
        HTTPException: 429 if the key's owning user has exceeded their
            tier's hourly request limit.
    """
    user = await UserRepository(db).get_by_user_id(key.user_id)
    tier = BillingTier(user.tier) if user is not None else BillingTier.FREE
    _enforce(request, identity=key.user_id, tier=tier)


async def enforce_dashboard_rate_limit(
    request: Request,
    user: User = Depends(get_dashboard_user),
) -> None:
    """Enforce the tier-based hourly rate limit for the dashboard surface.

    Add to the top-level dashboard router's ``dependencies=[...]`` list
    (``api/routers/dashboard/__init__.py``) so it applies to every dashboard
    endpoint, including ``POST /dashboard/scrape`` — previously entirely
    unlimited and untracked (Fix 2).

    Args:
        request: The current request.
        user: The Clerk-resolved dashboard user (identity + tier source).

    Raises:
        HTTPException: 429 if the user has exceeded their tier's hourly
            request limit — shared with any API keys the same user owns
            (ADR-008: both surfaces resolve to the same ``User``).
    """
    tier = BillingTier(user.tier)
    _enforce(request, identity=user.user_id, tier=tier)
