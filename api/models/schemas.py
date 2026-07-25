"""Pydantic request/response models for the Parsify API."""

from datetime import datetime
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, HttpUrl


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class JobStatus(str, Enum):
    """Status of a scrape/process job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class BillingTier(str, Enum):
    """Subscription billing tiers."""

    FREE = "free"
    PRO = "pro"
    ENTERPRISE = "enterprise"


# ---------------------------------------------------------------------------
# Scrape models
# ---------------------------------------------------------------------------

# The scraping engine (``docscraper.core.scraper.DocumentationScraper`` via
# ``docscraper.utils.scraper_helpers.save_content``) unconditionally writes
# markdown with a fixed frontmatter shape -- there is no format branch
# anywhere in that code path. ``ScrapeRequest.output_format`` previously
# accepted any string and silently ignored it (``ScraperService.start_scrape``
# never received the value at all), which is exactly the silent-fallback
# fail-loud.md forbids: the API promised a choice it did not honor. Rather
# than implement multi-format output the engine cannot produce, the request
# is now validated against this set at the router layer (see
# ``api/routers/scrape.py`` and ``api/routers/dashboard/jobs.py``) so an
# unsupported value gets an honest 400 instead of being silently discarded.
# Existing callers already sending the default ("markdown") are unaffected.
SUPPORTED_SCRAPE_OUTPUT_FORMATS = frozenset({"markdown"})


class ScrapeRequest(BaseModel):
    """Request body for POST /api/v1/scrape."""

    url: HttpUrl = Field(..., description="Documentation website URL to scrape")
    max_pages: int = Field(
        default=100, ge=1, le=10000, description="Maximum pages to scrape"
    )
    output_format: str = Field(
        default="markdown",
        description=(
            "Output format. Only 'markdown' is currently supported -- the "
            "scraping engine has no other output path. Any other value is "
            "rejected with 400 UNSUPPORTED_OUTPUT_FORMAT at submission time "
            "(see SUPPORTED_SCRAPE_OUTPUT_FORMATS)."
        ),
    )
    webhook_url: Optional[HttpUrl] = Field(
        default=None, description="URL for job completion callback"
    )


class ScrapeResponse(BaseModel):
    """Response body for POST /api/v1/scrape."""

    job_id: str = Field(..., description="Unique job identifier")
    status: JobStatus = Field(default=JobStatus.PENDING)
    message: str = Field(default="Job submitted successfully")
    created_at: datetime


# ---------------------------------------------------------------------------
# Process models (#18)
# ---------------------------------------------------------------------------

class ProcessRequest(BaseModel):
    """Request body for POST /api/v1/process."""

    input_dir: str = Field(
        ..., description="Path to directory containing scraped markdown files"
    )
    use_llm: bool = Field(
        default=False, description="Whether to use LLM for AI classification"
    )
    output_format: str = Field(default="markdown", description="Output format")
    webhook_url: Optional[HttpUrl] = Field(
        default=None, description="URL for job completion callback"
    )


class ProcessResponse(BaseModel):
    """Response body for POST /api/v1/process."""

    job_id: str = Field(..., description="Unique job identifier")
    status: JobStatus = Field(default=JobStatus.PENDING)
    message: str = Field(default="Process job submitted successfully")
    created_at: datetime


# ---------------------------------------------------------------------------
# Job models (#16, #17)
# ---------------------------------------------------------------------------

class JobStatusResponse(BaseModel):
    """Response body for GET /api/v1/jobs/{id}."""

    job_id: str
    status: JobStatus
    job_type: str = "scrape"
    progress: float = Field(
        default=0.0, ge=0.0, le=100.0, description="Progress percentage"
    )
    pages_scraped: int = Field(default=0)
    pages_failed: int = Field(default=0)
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    error_message: Optional[str] = None


class JobResultResponse(BaseModel):
    """Response body for GET /api/v1/jobs/{id}/result.

    ``error_message`` (added alongside the ``CANCELLED`` terminal-status
    fix) gives ``failed`` and ``cancelled`` jobs the same explanation this
    endpoint's sibling ``GET /jobs/{id}`` (``JobStatusResponse``) already
    exposes -- previously a caller had to poll the status endpoint
    separately just to learn *why* a non-completed terminal job ended that
    way.
    """

    job_id: str
    status: JobStatus
    total_pages: int = Field(default=0)
    failed_pages: int = Field(default=0)
    output_files: list[str] = Field(
        default_factory=list,
        description=(
            "Filenames relative to the job's output directory, exactly as "
            "expected by the 'file' query parameter of the download "
            "endpoint. Derived from a scan of what was actually written to "
            "disk, not from the crawled URLs."
        ),
    )
    summary: Optional[dict[str, Any]] = None
    completed_at: Optional[datetime] = None
    error_message: Optional[str] = Field(
        default=None,
        description=(
            "Why the job did not complete successfully. Set for 'failed' "
            "jobs (the scraper's raised error) and, when known, for "
            "'cancelled' jobs (who/what triggered the cancellation). "
            "Always None for 'completed' jobs."
        ),
    )


# ---------------------------------------------------------------------------
# Auth models (#20, #21)
# ---------------------------------------------------------------------------

class UserCreateRequest(BaseModel):
    """Request body for POST /api/v1/auth/register."""

    email: str = Field(..., description="User email address")
    name: Optional[str] = Field(default=None, description="Display name")


class UserResponse(BaseModel):
    """User information (public)."""

    user_id: str
    email: str
    name: Optional[str] = None
    tier: BillingTier = BillingTier.FREE
    created_at: datetime


class APIKeyCreateRequest(BaseModel):
    """Request body for POST /api/v1/auth/keys."""

    name: str = Field(..., min_length=1, max_length=100, description="Key label")


class APIKeyResponse(BaseModel):
    """API key info returned at creation (includes full key ONCE)."""

    key_id: str
    name: str
    prefix: str = Field(description="Visible prefix (pk_xxxxxxxx)")
    key: Optional[str] = Field(
        default=None, description="Full API key — shown only at creation"
    )
    created_at: datetime
    is_active: bool = True


class APIKeyListResponse(BaseModel):
    """List of API keys (no full key exposed)."""

    keys: list[APIKeyResponse]
    total: int


# ---------------------------------------------------------------------------
# Billing models (#26, #27, #28, #29)
# ---------------------------------------------------------------------------

class PlanInfo(BaseModel):
    """Billing plan details."""

    tier: BillingTier
    name: str
    requests_per_hour: int
    max_pages_per_request: int
    max_concurrent_jobs: int
    price_monthly_cents: int
    stripe_price_id: Optional[str] = None


class CheckoutRequest(BaseModel):
    """Request body for POST /api/v1/billing/checkout."""

    tier: BillingTier = Field(..., description="Target billing tier")
    success_url: HttpUrl = Field(..., description="Redirect URL on success")
    cancel_url: HttpUrl = Field(..., description="Redirect URL on cancel")


class CheckoutResponse(BaseModel):
    """Response body for POST /api/v1/billing/checkout."""

    checkout_url: str = Field(description="Stripe checkout session URL")
    session_id: str


class SubscriptionResponse(BaseModel):
    """Current subscription status."""

    user_id: str
    tier: BillingTier
    stripe_subscription_id: Optional[str] = None
    current_period_end: Optional[datetime] = None
    is_active: bool = True


# ---------------------------------------------------------------------------
# Usage models (#25, #29, #30)
# ---------------------------------------------------------------------------

class UsageRecord(BaseModel):
    """Single usage event."""

    timestamp: datetime
    endpoint: str
    method: str
    status_code: int
    response_time_ms: float
    key_id: Optional[str] = None


class UsageSummaryResponse(BaseModel):
    """Aggregated usage summary."""

    key_id: str
    tier: BillingTier
    period_start: datetime
    period_end: datetime
    total_requests: int
    requests_limit: int
    pages_scraped: int
    is_over_limit: bool = False
    overage_percentage: float = 0.0


class DailyUsageResponse(BaseModel):
    """Usage breakdown by day."""

    date: str
    request_count: int
    pages_scraped: int
    errors: int


# ---------------------------------------------------------------------------
# Webhook models (#22)
# ---------------------------------------------------------------------------

class WebhookPayload(BaseModel):
    """Payload sent to webhook URLs on job completion."""

    event: str = Field(description="Event type, e.g. 'job.completed'")
    job_id: str
    status: JobStatus
    result: Optional[dict[str, Any]] = None
    timestamp: datetime


# ---------------------------------------------------------------------------
# Standard response wrappers
# ---------------------------------------------------------------------------

class ErrorResponse(BaseModel):
    """Standard error response."""

    code: str = Field(..., description="Error code")
    message: str = Field(..., description="Human-readable error message")
    details: Optional[dict[str, Any]] = None


class MetaResponse(BaseModel):
    """Metadata included in all API responses."""

    request_id: str
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(__import__("datetime").timezone.utc)
    )
    page: Optional[int] = None
    per_page: Optional[int] = None
    total: Optional[int] = None


class APIResponse(BaseModel):
    """Standard API response wrapper."""

    data: Optional[Any] = None
    error: Optional[ErrorResponse] = None
    meta: MetaResponse
