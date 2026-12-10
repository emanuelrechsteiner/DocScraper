"""Scrape router — POST /api/v1/scrape endpoint."""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import APIKey
from ..db.repositories import JobRepository
from ..db.session import get_db_session
from ..middleware.auth import require_auth
from ..middleware.rate_limit import enforce_api_key_rate_limit
from ..models.schemas import (
    SUPPORTED_SCRAPE_OUTPUT_FORMATS,
    APIResponse,
    JobStatus,
    MetaResponse,
    ScrapeRequest,
    ScrapeResponse,
)
from ..security.url_guard import SSRFValidationError, validate_public_url

# Router-wide auth: every route on this router requires a valid API key, so a
# future endpoint added here can't accidentally ship unauthenticated.
# Fix 1: also router-wide tier rate limiting, keyed on the verified caller
# (api/middleware/rate_limit.py) — scrape jobs are the costliest operation
# on this API (real compute + OpenAI calls), so this is the router that
# most needed enforcement to actually be wired up.
router = APIRouter(
    tags=["scrape"],
    dependencies=[Depends(require_auth), Depends(enforce_api_key_rate_limit)],
)


@router.post("/scrape", response_model=APIResponse, status_code=202)
async def create_scrape_job(
    request: ScrapeRequest,
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Submit a new documentation scrape job.

    The job runs asynchronously. Use GET /api/v1/jobs/{id} to check status.

    Args:
        request: Validated scrape request containing URL and options.
        key: Authenticated API key (identifies the job owner).
        db: Injected async database session.

    Returns:
        APIResponse wrapping a ScrapeResponse with the new job_id.

    Raises:
        HTTPException: 400 if the target URL or webhook URL points at a
            private/internal network address (SSRF guard), or if
            *output_format* is not supported by the scraping engine.
    """
    if request.output_format not in SUPPORTED_SCRAPE_OUTPUT_FORMATS:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "UNSUPPORTED_OUTPUT_FORMAT",
                "message": (
                    f"output_format={request.output_format!r} is not "
                    "supported. The scraping engine only produces markdown "
                    f"output; supported values: "
                    f"{sorted(SUPPORTED_SCRAPE_OUTPUT_FORMATS)}."
                ),
            },
        )

    try:
        await validate_public_url(str(request.url))
        if request.webhook_url:
            await validate_public_url(str(request.webhook_url))
    except SSRFValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "UNSAFE_URL", "message": str(exc)},
        ) from exc

    repo = JobRepository(db)
    job = await repo.create(
        url=str(request.url),
        job_type="scrape",
        max_pages=request.max_pages,
        output_format=request.output_format,
        webhook_url=str(request.webhook_url) if request.webhook_url else None,
        owner_key_id=key.key_id,
    )

    return APIResponse(
        data=ScrapeResponse(
            job_id=job.job_id,
            status=JobStatus.PENDING,
            message="Scrape job submitted successfully",
            created_at=job.created_at,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
