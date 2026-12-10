"""Jobs router — GET /api/v1/jobs endpoints (#16, #17)."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import APIKey
from ..db.repositories import JobRepository
from ..db.session import get_db_session
from ..middleware.auth import require_auth
from ..middleware.rate_limit import enforce_api_key_rate_limit
from ..models.schemas import (
    APIResponse,
    JobResultResponse,
    JobStatus,
    JobStatusResponse,
    MetaResponse,
)

# Router-wide auth: every route on this router requires a valid API key, so a
# future endpoint added here can't accidentally ship unauthenticated. Owner
# scoping (below) additionally prevents an authenticated caller from reading
# another caller's jobs. Fix 1: also router-wide tier rate limiting
# (api/middleware/rate_limit.py).
router = APIRouter(
    tags=["jobs"],
    dependencies=[Depends(require_auth), Depends(enforce_api_key_rate_limit)],
)


@router.get("/jobs/{job_id}", response_model=APIResponse)
async def get_job_status(
    job_id: str,
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get the current status of a job (#16).

    Args:
        job_id: Unique job identifier returned by POST /scrape or /process.
        key: Authenticated API key — the job must be owned by this key.
        db: Injected async database session.

    Returns:
        APIResponse wrapping a JobStatusResponse.

    Raises:
        HTTPException: 404 if job not found, or not owned by *key* (a
            mismatch is reported identically to "not found" so callers can't
            probe for the existence of other users' job IDs).
    """
    repo = JobRepository(db)
    job = await repo.get(job_id, owner_key_id=key.key_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "JOB_NOT_FOUND", "message": f"Job {job_id} not found"},
        )

    return APIResponse(
        data=JobStatusResponse(
            job_id=job.job_id,
            status=JobStatus(job.status),
            job_type=job.job_type,
            progress=job.progress,
            pages_scraped=job.pages_scraped,
            pages_failed=job.pages_failed,
            created_at=job.created_at,
            started_at=job.started_at,
            completed_at=job.completed_at,
            error_message=job.error_message,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.get("/jobs/{job_id}/result", response_model=APIResponse)
async def get_job_result(
    job_id: str,
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get the result of a completed job (#17).

    Args:
        job_id: Unique job identifier.
        key: Authenticated API key — the job must be owned by this key.
        db: Injected async database session.

    Returns:
        APIResponse wrapping a JobResultResponse.

    Raises:
        HTTPException: 404 if job not found or not owned by *key*; 409 if
            the job is still pending/running (neither ``completed``,
            ``failed``, nor ``cancelled`` -- all three are terminal states
            with a result to report; see
            ``api.routers.dashboard.results.get_dashboard_job_result`` for
            the identical fix and its rationale on this codebase's
            dashboard-surface twin of this endpoint).
    """
    repo = JobRepository(db)
    job = await repo.get(job_id, owner_key_id=key.key_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "JOB_NOT_FOUND", "message": f"Job {job_id} not found"},
        )

    terminal_statuses = {
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    }
    if job.status not in terminal_statuses:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "JOB_NOT_COMPLETE",
                "message": (
                    f"Job {job_id} is still {job.status}. "
                    f"Poll GET /jobs/{job_id} for status."
                ),
            },
        )

    return APIResponse(
        data=JobResultResponse(
            job_id=job.job_id,
            status=JobStatus(job.status),
            total_pages=job.pages_scraped,
            failed_pages=job.pages_failed,
            output_files=job.output_files or [],
            summary=job.summary,
            completed_at=job.completed_at,
            error_message=job.error_message,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.get("/jobs", response_model=APIResponse)
async def list_jobs(
    key: APIKey = Depends(require_auth),
    status: JobStatus | None = Query(default=None, description="Filter by status"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """List jobs owned by the authenticated API key.

    Args:
        key: Authenticated API key — results are scoped to this key's jobs.
        status: Optional status filter.
        limit: Maximum results to return.
        offset: Pagination offset.
        db: Injected async database session.

    Returns:
        APIResponse with paginated job list, scoped to the caller's jobs.
    """
    repo = JobRepository(db)
    status_str = status.value if status is not None else None
    jobs, total = await repo.list_jobs(
        owner_key_id=key.key_id, status=status_str, limit=limit, offset=offset
    )

    return APIResponse(
        data=[
            JobStatusResponse(
                job_id=j.job_id,
                status=JobStatus(j.status),
                job_type=j.job_type,
                progress=j.progress,
                pages_scraped=j.pages_scraped,
                pages_failed=j.pages_failed,
                created_at=j.created_at,
                started_at=j.started_at,
                completed_at=j.completed_at,
                error_message=j.error_message,
            ).model_dump(mode="json")
            for j in jobs
        ],
        meta=MetaResponse(
            request_id=f"req_{uuid.uuid4().hex[:12]}",
            page=(offset // limit) + 1,
            per_page=limit,
            total=total,
        ),
    )
