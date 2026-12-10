"""Shared helpers for the dashboard job endpoints (jobs.py, results.py).

Private module (leading underscore) — not part of the dashboard router
package's public surface, just a split-out to keep jobs.py and results.py
each under the project's line-length guideline without duplicating logic.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import Job, User
from ...db.repositories import APIKeyRepository
from ...models.dashboard_schemas import DashboardJobResponse
from ...models.schemas import JobStatus


async def owned_key_ids(user: User, db: AsyncSession) -> list[str]:
    """Return every API key ID (active or revoked) owned by *user*.

    Revoked keys are included deliberately: a job submitted before its key
    was revoked must remain visible to its owner in the dashboard.

    Args:
        user: Clerk-resolved dashboard user.
        db: Injected async database session.

    Returns:
        List of key_id strings (may be empty).
    """
    key_repo = APIKeyRepository(db)
    keys = await key_repo.list_for_user(user.user_id)
    return [k.key_id for k in keys]


def to_dashboard_job(job: Job) -> DashboardJobResponse:
    """Map a Job ORM object to the dashboard's response shape.

    Args:
        job: A ``Job`` ORM object.

    Returns:
        A ``DashboardJobResponse`` matching the frontend ``Job`` interface.
    """
    return DashboardJobResponse(
        job_id=job.job_id,
        status=JobStatus(job.status),
        url=job.url,
        job_type=job.job_type,
        max_pages=job.max_pages,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        pages_scraped=job.pages_scraped,
        pages_failed=job.pages_failed,
        progress=job.progress,
        error_message=job.error_message,
        output_files=job.output_files,
        summary=job.summary,
    )
