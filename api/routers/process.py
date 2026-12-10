"""Process router — POST /api/v1/process endpoint (#18)."""

import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db.models import APIKey
from ..db.repositories import JobRepository
from ..db.session import get_db_session
from ..middleware.auth import require_auth
from ..middleware.rate_limit import enforce_api_key_rate_limit
from ..models.schemas import (
    APIResponse,
    JobStatus,
    MetaResponse,
    ProcessRequest,
    ProcessResponse,
)
from ..security.path_guard import PathTraversalError, resolve_within_base
from ..security.url_guard import SSRFValidationError, validate_public_url

# Router-wide auth: every route on this router requires a valid API key, so a
# future endpoint added here can't accidentally ship unauthenticated.
# Fix 1: also router-wide tier rate limiting (api/middleware/rate_limit.py).
router = APIRouter(
    tags=["process"],
    dependencies=[Depends(require_auth), Depends(enforce_api_key_rate_limit)],
)


@router.post("/process", response_model=APIResponse, status_code=202)
async def create_process_job(
    request: ProcessRequest,
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Submit a new document processing job (#18).

    Processes previously scraped markdown files through the cleaning
    and classification pipeline (PostScraperCleaner + DocPostProcessor).

    The job runs asynchronously. Use GET /api/v1/jobs/{id} to check status.

    Args:
        request: Validated process request with input directory and options.
        key: Authenticated API key (identifies the job owner).
        db: Injected async database session.

    Returns:
        APIResponse wrapping a ProcessResponse with the new job_id.

    Raises:
        HTTPException: 400 if ``input_dir`` escapes the configured sandbox
            base directory, or ``webhook_url`` targets a private/internal
            network address (SSRF guard).
    """
    try:
        resolved_input_dir = resolve_within_base(
            request.input_dir, Path(settings.process_input_base_dir)
        )
    except PathTraversalError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_INPUT_DIR", "message": str(exc)},
        ) from exc

    if request.webhook_url:
        try:
            await validate_public_url(str(request.webhook_url))
        except SSRFValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "UNSAFE_URL", "message": str(exc)},
            ) from exc

    repo = JobRepository(db)
    job = await repo.create(
        url=str(resolved_input_dir),
        job_type="process",
        output_format=request.output_format,
        webhook_url=str(request.webhook_url) if request.webhook_url else None,
        owner_key_id=key.key_id,
    )

    return APIResponse(
        data=ProcessResponse(
            job_id=job.job_id,
            status=JobStatus.PENDING,
            message="Process job submitted successfully",
            created_at=job.created_at,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
