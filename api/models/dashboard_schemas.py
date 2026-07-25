"""Pydantic models for the Clerk-authenticated dashboard surface.

Kept separate from ``api/models/schemas.py`` (the API-key-authenticated
surface's models) for two reasons: it keeps that file under the project's
line-length guideline, and it makes the dashboard's response shapes —
which in several places deliberately differ from their API-key-surface
counterparts to match what ``dashboard/app/hooks/use-parsify.ts`` expects —
easy to audit as a single, self-contained contract.
"""

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

from .schemas import JobStatus


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------


class DashboardUserResponse(BaseModel):
    """The authenticated dashboard user's profile (matches ``UserProfile``)."""

    user_id: str
    email: str
    name: Optional[str] = None
    tier: str
    clerk_user_id: Optional[str] = None
    stripe_customer_id: Optional[str] = None
    created_at: Optional[datetime] = None


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------


class APIKeyPublic(BaseModel):
    """Public API key metadata — never includes the raw key value."""

    key_id: str
    name: str
    prefix: str = Field(description="Visible prefix (pk_xxxxxxxx)")
    is_active: bool
    created_at: datetime


class DashboardCreateKeyResponse(BaseModel):
    """Response body for POST /api/v1/dashboard/keys.

    Deliberately a nested ``{key, raw_key}`` shape (rather than the flat
    ``APIKeyResponse`` used by ``POST /auth/keys``) to match the dashboard's
    ``CreateKeyResponse`` TypeScript interface. The raw key is returned
    exactly once, here — it is never retrievable again.
    """

    key: APIKeyPublic
    raw_key: str


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------


class RateLimitInfo(BaseModel):
    """Current rate-limit window status."""

    limit: int
    used: int
    remaining: int


class DashboardUsageSummaryResponse(BaseModel):
    """Aggregated usage summary across all of the user's active API keys.

    Aggregation note: the underlying rate-limit bucket
    (``api.services.usage.UsageService``) is scoped per API key, not per
    user. This response sums the current-hour usage across every active
    key owned by the dashboard user, and scales ``rate_limit.limit``
    accordingly (tier-limit × active-key-count) so the numbers stay
    internally consistent. A user with zero keys sees an all-zero summary.
    """

    total_requests: int
    total_pages: int
    total_errors: int
    rate_limit: RateLimitInfo


class DashboardDailyUsageEntry(BaseModel):
    """Usage summed across the user's active keys for a single day."""

    date: str
    request_count: int
    pages_scraped: int
    errors: int


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


class DashboardJobResponse(BaseModel):
    """A single job as shown in the dashboard (matches the ``Job`` interface)."""

    job_id: str
    status: JobStatus
    url: Optional[str] = None
    job_type: str = "scrape"
    max_pages: Optional[int] = None
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    pages_scraped: int = 0
    pages_failed: int = 0
    progress: float = Field(default=0.0, ge=0.0, le=100.0)
    error_message: Optional[str] = None
    output_files: Optional[list[Any]] = None
    summary: Optional[dict[str, Any]] = None


class DashboardJobsListResponse(BaseModel):
    """Response body for GET /api/v1/dashboard/jobs.

    Deliberately nests pagination fields alongside the job list under
    ``data`` (matching the dashboard's ``JobsResponse`` interface), rather
    than following the sibling ``GET /api/v1/jobs`` convention of putting
    pagination in ``meta``.
    """

    jobs: list[DashboardJobResponse]
    total: int
    page: int
    per_page: int


# ---------------------------------------------------------------------------
# Billing
# ---------------------------------------------------------------------------


class DashboardSubscriptionResponse(BaseModel):
    """Current subscription status (matches the ``Subscription`` interface).

    ``status``, ``current_period_end``, and ``cancel_at_period_end`` are now
    persisted from real Stripe ``customer.subscription.created``/``.updated``/
    ``.deleted`` webhook events
    (``api/services/billing.py::_handle_subscription_updated_db``/
    ``_handle_subscription_deleted_db``) rather than being derived/faked.

    Doc-drift note (2026-07): this docstring previously flagged
    ``customer.subscription.created`` as an unhandled residual gap — status
    would stay at its coarse fallback between checkout and the first
    ``.updated`` event. That gap is closed as of commit c77cd50:
    ``.created`` (the event Stripe fires once, when a subscription first
    comes into existence via Checkout) now routes through
    ``_handle_subscription_updated_db`` — the identical handler ``.updated``
    uses, since both deliver the same ``Subscription`` payload shape — and
    this is the handler actually reached by the live webhook route (``POST
    /api/v1/billing/webhooks`` -> ``handle_webhook_event_with_repo``, see
    ``api/routers/billing.py``). The gap survives only in
    ``BillingService.handle_webhook_event`` (no ``_with_repo`` suffix), an
    older in-memory-only method that still does not route ``.created`` at
    all — but that method is not wired to any router today, so it does not
    affect what a real Stripe webhook call does.

    For a user who has never had ANY Stripe subscription event (e.g. still
    on the free tier, never checked out), ``current_period_end``/
    ``cancel_at_period_end`` are honestly ``None``/``False`` — there is
    genuinely nothing to report — and ``status`` falls back to a coarse
    "active"/"inactive" derived from tier.
    """

    tier: str
    status: str
    stripe_customer_id: Optional[str] = None
    current_period_end: Optional[datetime] = None
    cancel_at_period_end: bool = False


class DashboardCheckoutRequest(BaseModel):
    """Request body for POST /api/v1/dashboard/billing/checkout.

    Matches what the dashboard actually sends (a Stripe ``price_id``),
    unlike the API-key surface's ``CheckoutRequest`` which takes an
    explicit ``tier`` + redirect URLs. The router resolves *price_id* to a
    ``BillingTier`` and supplies its own redirect URLs.
    """

    price_id: str = Field(..., min_length=1, description="Stripe price ID")
