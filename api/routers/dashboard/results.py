"""Dashboard job-result endpoints: JSON result and file download.

* ``GET /jobs/{id}/result``   — JSON result (reuses JobResultResponse as-is).
* ``GET /jobs/{id}/download`` — stream a single result file, path-guarded.

The download endpoint is the second of the two core workflows previously
missing from the web GUI entirely.
"""

import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import User
from ...db.repositories import JobRepository
from ...db.session import get_db_session
from ...middleware.clerk_auth import get_dashboard_user
from ...models.schemas import APIResponse, JobResultResponse, JobStatus, MetaResponse
from ...security.path_guard import PathTraversalError, resolve_within_base
from ._job_helpers import owned_key_ids

# Router-wide auth: every route on this router requires a valid Clerk
# session, so a future endpoint added here can't accidentally ship
# unauthenticated.
router = APIRouter(tags=["dashboard"], dependencies=[Depends(get_dashboard_user)])


@router.get("/jobs/{job_id}/result", response_model=APIResponse)
async def get_dashboard_job_result(
    job_id: str,
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Get the JSON result of a completed job owned by the dashboard user.

    Args:
        job_id: Public job identifier.
        user: Clerk-resolved dashboard user.
        db: Injected async database session.

    Returns:
        APIResponse wrapping a JobResultResponse (reused as-is from the
        API-key surface — same shape fits the dashboard's needs).

    Raises:
        HTTPException: 404 if not found/not owned; 409 if not yet complete.
    """
    key_ids = await owned_key_ids(user, db)
    repo = JobRepository(db)
    job = await repo.get_for_user(job_id, user_id=user.user_id, key_ids=key_ids)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "JOB_NOT_FOUND", "message": f"Job {job_id} not found"},
        )

    terminal_statuses = {JobStatus.COMPLETED.value, JobStatus.FAILED.value}
    if job.status not in terminal_statuses:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "JOB_NOT_COMPLETE",
                "message": (
                    f"Job {job_id} is still {job.status}. "
                    f"Poll GET /dashboard/jobs/{job_id} for status."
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
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.get("/jobs/{job_id}/download")
async def download_dashboard_job_file(
    job_id: str,
    file: str = Query(
        ..., description="Filename relative to the job's output directory"
    ),
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> FileResponse:
    """Download a single result file from a completed job's output directory.

    Missing-workflow fix: the web GUI previously had no way to retrieve
    result files at all. *file* is client-supplied, so it is resolved and
    confined to the job's own output directory via
    ``api.security.path_guard.resolve_within_base`` before anything is read
    from disk — the same guard already used for ``ProcessRequest.input_dir``.

    Args:
        job_id: Public job identifier.
        file: Filename (or relative path) within the job's output directory.
        user: Clerk-resolved dashboard user.
        db: Injected async database session.

    Returns:
        A FileResponse streaming the requested file.

    Raises:
        HTTPException: 404 if the job is not found/not owned, or if no such
            file exists; 409 if the job has not completed yet; 400 if
            *file* attempts to escape the job's output directory.
    """
    key_ids = await owned_key_ids(user, db)
    repo = JobRepository(db)
    job = await repo.get_for_user(job_id, user_id=user.user_id, key_ids=key_ids)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "JOB_NOT_FOUND", "message": f"Job {job_id} not found"},
        )

    if job.status != JobStatus.COMPLETED.value:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "JOB_NOT_COMPLETE",
                "message": f"Job {job_id} is still {job.status}.",
            },
        )

    output_dir = (job.summary or {}).get("output_dir") if job.summary else None
    if not output_dir:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "RESULT_FILE_NOT_FOUND",
                "message": f"No output directory recorded for job {job_id}",
            },
        )

    try:
        target = resolve_within_base(file, Path(output_dir))
    except PathTraversalError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILE_PATH", "message": str(exc)},
        ) from exc

    if not target.is_file():
        raise HTTPException(
            status_code=404,
            detail={
                "code": "RESULT_FILE_NOT_FOUND",
                "message": f"File {file!r} not found for job {job_id}",
            },
        )

    return FileResponse(path=target, filename=target.name)
