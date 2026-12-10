"""Dashboard job endpoints: create, list, and inspect a single job.

* ``POST /scrape``     — start a scrape job from the dashboard (previously
  missing from the web GUI entirely — only the API-key surface could).
* ``GET  /jobs``       — list jobs owned by the dashboard user.
* ``GET  /jobs/{id}``  — inspect a single owned job.

Result retrieval/download lives in ``results.py`` (kept separate to stay
under the project's per-file line-length guideline).

Ownership: a job submitted here has no API key, so it is scoped by
``owner_user_id`` (see api/db/models.py, ADR-008). Listing/inspection also
includes jobs submitted via any API key the same dashboard user owns —
both surfaces resolve to the same ``User``.
"""

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import User
from ...db.repositories import JobRepository
from ...db.session import get_db_session
from ...middleware.clerk_auth import get_dashboard_user
from ...models.dashboard_schemas import DashboardJobsListResponse
from ...models.schemas import (
    SUPPORTED_SCRAPE_OUTPUT_FORMATS,
    APIResponse,
    JobStatus,
    MetaResponse,
    ScrapeRequest,
    ScrapeResponse,
)
from ...security.url_guard import SSRFValidationError, validate_public_url
from ._job_helpers import owned_key_ids, to_dashboard_job

# Router-wide auth: every route on this router requires a valid Clerk
# session, so a future endpoint added here can't accidentally ship
# unauthenticated.
router = APIRouter(tags=["dashboard"], dependencies=[Depends(get_dashboard_user)])


@router.post("/scrape", response_model=APIResponse, status_code=202)
async def create_dashboard_scrape_job(
    request: ScrapeRequest,
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Submit a new documentation scrape job from the dashboard.

    Missing-workflow fix: the web GUI previously had no way to start a
    scrape job at all — only the API-key surface (``POST /api/v1/scrape``)
    could. This is the Clerk-authenticated equivalent: same request shape,
    same SSRF guard, but the job is owned by the dashboard user directly
    (``owner_user_id``) rather than an API key.

    Args:
        request: Validated scrape request containing URL and options.
        user: Clerk-resolved dashboard user (identifies the job owner).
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
        owner_user_id=user.user_id,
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


@router.get("/jobs", response_model=APIResponse)
async def list_dashboard_jobs(
    user: User = Depends(get_dashboard_user),
    status: Optional[JobStatus] = Query(default=None, description="Filter by status"),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50, ge=1, le=100),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """List jobs owned by the authenticated dashboard user.

    Includes jobs submitted directly through the dashboard as well as jobs
    submitted via any API key the same user owns.

    Args:
        user: Clerk-resolved dashboard user.
        status: Optional status filter.
        page: 1-indexed page number.
        per_page: Page size.
        db: Injected async database session.

    Returns:
        APIResponse wrapping a DashboardJobsListResponse.
    """
    key_ids = await owned_key_ids(user, db)
    repo = JobRepository(db)
    status_str = status.value if status is not None else None
    jobs, total = await repo.list_for_user(
        user_id=user.user_id,
        key_ids=key_ids,
        status=status_str,
        limit=per_page,
        offset=(page - 1) * per_page,
    )

    return APIResponse(
        data=DashboardJobsListResponse(
            jobs=[to_dashboard_job(j) for j in jobs],
            total=total,
            page=page,
            per_page=per_page,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.get("/jobs/{job_id}", response_model=APIResponse)
async def get_dashboard_job(
    job_id: str,
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get a single job owned by the authenticated dashboard user.

    Args:
        job_id: Public job identifier.
        user: Clerk-resolved dashboard user.
        db: Injected async database session.

    Returns:
        APIResponse wrapping a DashboardJobResponse.

    Raises:
        HTTPException: 404 if not found, or owned by a different user (a
            mismatch is reported identically to "not found").
    """
    key_ids = await owned_key_ids(user, db)
    repo = JobRepository(db)
    job = await repo.get_for_user(job_id, user_id=user.user_id, key_ids=key_ids)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "JOB_NOT_FOUND", "message": f"Job {job_id} not found"},
        )

    return APIResponse(
        data=to_dashboard_job(job).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
