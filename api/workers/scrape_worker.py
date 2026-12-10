"""ARQ background job workers (#19).

Defines async task functions that process scrape and process jobs
in the background. Workers are managed by ARQ (Redis-backed).

Workers run outside of the FastAPI request context, so they create
their own database sessions via ``async_session_factory()``.

Fix 4: ``run_scrape_job`` is also where a completed job's page count is
attributed to the owning user's usage bucket
(``api.services.usage.UsageService.record_job_pages``) — the HTTP-request
middleware that records everything else about usage
(``api.middleware.usage.UsageTrackingMiddleware``) runs at submission time,
before any page has been scraped, so it can never know this number. See
``_resolve_billing_user_id`` for how a job's owner (dashboard user or
API-key) is mapped to the same ``User.user_id`` bucket rate-limit
enforcement uses.

See ADR-003 for design rationale.

Result-download bug fix: ``run_scrape_job`` persists two distinct,
non-interchangeable lists onto the completed ``Job`` row. ``job.output_files``
(via ``_list_output_files``) is a directory scan of what actually landed on
disk -- these are the values the download endpoint
(``api.routers.dashboard.results.download_dashboard_job_file``) resolves
*file* against. ``job.summary["visited_urls"]`` (unchanged, still the raw
``ScraperService.start_scrape`` result) is the crawled *URLs*, kept for
diagnostics/debugging -- it was never a filename and must not be treated as
one.

Usage:
    arq api.workers.scrape_worker.WorkerSettings
"""

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db.engine import async_session_factory
from ..db.models import APIKey, Job
from ..db.repositories import JobRepository
from ..models.schemas import JobStatus
from ..security.path_guard import resolve_within_base
from ..security.url_guard import validate_public_url
from ..services.usage import usage_service
from ..services.webhook import webhook_service

logger = logging.getLogger(__name__)


async def _resolve_billing_user_id(job: Job, session: AsyncSession) -> Optional[str]:
    """Resolve the ``User.user_id`` usage should attribute *job* to.

    Mirrors the identity resolution ``api.middleware.rate_limit`` performs
    at request time (ADR-008), so a job's page consumption lands in the
    same bucket its submission was rate-limited against:

    * A dashboard-submitted job already carries ``owner_user_id`` directly.
    * An API-key-submitted job carries only the key's own ``owner_key_id``
      (the key's public ``key_id``, not a user id) and must be resolved to
      that key's owning user — the same ``APIKey.user_id`` column
      ``api.middleware.rate_limit.enforce_api_key_rate_limit`` reads for
      the equivalent HTTP-path resolution.

    Args:
        job: The job whose owner is being resolved.
        session: Active async DB session for this worker run (reused, no
            new connection).

    Returns:
        The resolved ``User.user_id``, or ``None`` if neither owner field
        is set, or ``owner_key_id`` no longer matches any API key (e.g. the
        key was deleted after the job was submitted). Callers must not
        guess an identity in that case — see fail-loud.md.
    """
    if job.owner_user_id:
        return job.owner_user_id

    if job.owner_key_id:
        result = await session.execute(
            select(APIKey).where(APIKey.key_id == job.owner_key_id)
        )
        api_key = result.scalar_one_or_none()
        if api_key is not None:
            return api_key.user_id
        logger.error(
            "Job %s owner_key_id=%s no longer matches any API key; cannot "
            "resolve a billing identity for its page usage. Pages are NOT "
            "silently attributed to any user's bucket.",
            job.job_id,
            job.owner_key_id,
        )
        return None

    logger.error(
        "Job %s has neither owner_key_id nor owner_user_id set; cannot "
        "resolve a billing identity for its page usage. Pages are NOT "
        "silently attributed to any user's bucket.",
        job.job_id,
    )
    return None


def _list_output_files(output_dir: Path) -> list[str]:
    """Enumerate the files actually written to *output_dir* on disk.

    Job download bug fix: the ``output_files`` value persisted on the job
    record must be filenames a client can hand back to
    ``GET /dashboard/jobs/{id}/download?file=...`` (path-guarded via
    ``api.security.path_guard.resolve_within_base``). Deriving those names
    from the crawl's ``visited_urls`` via
    ``docscraper.utils.scraper_helpers.clean_filename`` was considered and
    rejected: it would duplicate that function's URL-to-filename transform
    (character substitution, 200-char truncation, hash suffix) in a second
    place, and any future change to ``clean_filename`` would silently
    desync the two -- neither a compile error nor a test failure would
    catch it, only a live 404 for users. A directory scan can never drift
    from what is actually downloadable because it *is* what is
    downloadable.

    Scanned recursively (``rglob``) rather than with a flat ``iterdir()``:
    the download endpoint's *file* parameter already documents itself as
    accepting "a filename or relative path" (subdirectory segments
    included), so a future scraper change that nests output under
    subdirectories is not silently misrepresented by a flat listing.
    Currently ``DocumentationScraper`` writes every page directly under
    its output directory (``clean_filename`` replaces ``/`` with ``_``,
    so no nesting occurs in practice today) plus one flat
    ``_scrape_summary.json`` -- both are real files on disk and are
    deliberately included, not filtered by extension, so the listing
    stays "whatever is really there" rather than a second guess at what
    the caller probably wants.

    Args:
        output_dir: The job's output directory, as returned by
            ``ScraperService.start_scrape`` (``result["output_dir"]``).

    Returns:
        Sorted, forward-slash relative paths (relative to *output_dir*) of
        every regular file found. Empty if *output_dir* does not exist --
        logged, not raised: in real runs ``DocumentationScraper.__init__``
        always creates the directory (even for a zero-page scrape), so a
        missing directory here only happens under a fully mocked test
        double, not a recoverable-but-hidden production error.
    """
    if not output_dir.is_dir():
        logger.warning(
            "Scrape output directory %s does not exist; recording an "
            "empty output_files list for this job.",
            output_dir,
        )
        return []

    return sorted(
        path.relative_to(output_dir).as_posix()
        for path in output_dir.rglob("*")
        if path.is_file()
    )


async def run_scrape_job(ctx: dict[str, Any], job_id: str) -> dict[str, Any]:
    """Execute a scrape job in the background.

    Args:
        ctx: ARQ worker context (contains Redis connection).
        job_id: The job to execute.

    Returns:
        Dict with scrape results.
    """
    factory = async_session_factory()
    async with factory() as session:
        repo = JobRepository(session)
        job = await repo.get(job_id)
        if job is None:
            logger.error("Scrape job %s not found in store", job_id)
            return {"error": "Job not found"}

        if not job.url:
            logger.error("Scrape job %s has no target URL", job_id)
            await repo.update(
                job_id, status=JobStatus.FAILED.value, error="Missing target URL"
            )
            return {"error": "Job has no URL"}

        now = datetime.now(timezone.utc)
        await repo.update(job_id, status=JobStatus.RUNNING.value, started_at=now)
        logger.info("Starting scrape job %s for %s", job_id, job.url)

        try:
            # SSRF guard (#Fix4a), defense-in-depth: the router already
            # validated this URL at submission time, but a job can sit
            # queued for a while before a worker picks it up — re-validate
            # immediately before the scraper opens any connection, so a
            # DNS record repointed to an internal target after submission
            # (or a change made directly on a queued job) is still caught.
            await validate_public_url(job.url)

            from ..services.scraper_service import ScraperService

            service = ScraperService()
            result = await service.start_scrape(
                url=job.url,
                max_pages=job.max_pages if job.max_pages is not None else 100,
                job_id=job_id,
            )

            # Bug fix: ``output_files`` (the job field the download endpoint
            # resolves *file* against) must be real filenames on disk, not
            # the crawled URLs -- see ``_list_output_files`` docstring for
            # why a directory scan replaces the previous
            # ``list(result["visited_urls"])`` derivation. ``visited_urls``
            # itself is left untouched inside ``summary=result`` below: it
            # is still the record of which *URLs* were crawled, distinct
            # from ``output_files`` (which *files* that crawl produced).
            output_files = _list_output_files(Path(result["output_dir"]))

            await repo.update(
                job_id,
                status=JobStatus.COMPLETED.value,
                completed_at=datetime.now(timezone.utc),
                pages_scraped=result.get("pages_scraped", 0),
                pages_failed=result.get("pages_failed", 0),
                output_files=output_files,
                summary=result,
                progress=100.0,
            )
            await session.commit()
            pages_scraped = result.get("pages_scraped", 0)
            logger.info(
                "Scrape job %s completed: %d pages",
                job_id,
                pages_scraped,
            )

            # Fix 4 (#pages_scraped structurally always zero): this is the
            # only point in the system where the real page count is known —
            # see UsageService.record_job_pages for why it must attribute
            # only *successfully scraped* pages (not pages_failed) and why
            # it cannot reuse record()'s request-counting path.
            billing_user_id = await _resolve_billing_user_id(job, session)
            if billing_user_id is not None:
                usage_service.record_job_pages(
                    user_id=billing_user_id,
                    pages_count=pages_scraped,
                    job_id=job_id,
                    job_status="completed",
                )

            webhook_url = job.webhook_url
            if webhook_url:
                await webhook_service.send_job_completed(
                    webhook_url=webhook_url,
                    job_id=job_id,
                    status=JobStatus.COMPLETED,
                    result=result,
                )

            return result

        except Exception as exc:
            error_msg = str(exc)
            await repo.update(
                job_id,
                status=JobStatus.FAILED.value,
                completed_at=datetime.now(timezone.utc),
                error_message=error_msg,
            )
            await session.commit()
            logger.error(
                "Scrape job %s failed: %s", job_id, error_msg, exc_info=True
            )
            # Fix 4: deliberately NOT recording any page usage here. The
            # scraper instance and its partial visited_urls are local to
            # ScraperService.start_scrape and are never returned once it
            # raises, so this worker has no reliable partial-progress count
            # -- neither the true count nor 0 is knowable with confidence.
            # Per fail-loud.md, an unknown quantity must not be silently
            # booked as zero; this log line is the observable record of the
            # gap instead. See UsageService.record_job_pages docstring.
            logger.info(
                "Scrape job %s failed before completion; page usage is "
                "intentionally left unrecorded (no partial-progress "
                "visibility from the scraper on exception).",
                job_id,
            )

            webhook_url = job.webhook_url
            if webhook_url:
                await webhook_service.send_job_failed(
                    webhook_url=webhook_url,
                    job_id=job_id,
                    error_message=error_msg,
                )

            return {"error": error_msg}


async def run_process_job(ctx: dict[str, Any], job_id: str) -> dict[str, Any]:
    """Execute a document processing job in the background.

    Args:
        ctx: ARQ worker context.
        job_id: The job to execute.

    Returns:
        Dict with processing results.
    """
    factory = async_session_factory()
    async with factory() as session:
        repo = JobRepository(session)
        job = await repo.get(job_id)
        if job is None:
            logger.error("Process job %s not found in store", job_id)
            return {"error": "Job not found"}

        if not job.url:
            logger.error("Process job %s has no input directory", job_id)
            await repo.update(
                job_id, status=JobStatus.FAILED.value, error="Missing input path"
            )
            return {"error": "Job has no input path"}

        now = datetime.now(timezone.utc)
        await repo.update(job_id, status=JobStatus.RUNNING.value, started_at=now)
        logger.info("Starting process job %s for %s", job_id, job.url)

        try:
            from pathlib import Path

            from docscraper.core.processor import DocPostProcessor

            # Path-traversal guard (#Fix4b), defense-in-depth: the router
            # already resolved+confined this path at submission time, so
            # ``job.url`` should already be an absolute path inside the
            # sandbox base. Re-resolve it here relative to that same base so
            # a future caller/migration that writes an unvalidated `url`
            # directly to the jobs table can't sneak a traversal past this
            # worker.
            input_dir = resolve_within_base(
                job.url, Path(settings.process_input_base_dir)
            )
            output_dir = Path("process_output") / job_id
            output_dir.mkdir(parents=True, exist_ok=True)

            processor = DocPostProcessor(
                input_dir=str(input_dir),
                output_dir=str(output_dir),
            )
            await processor.process_all()

            result = {
                "input_dir": str(input_dir),
                "output_dir": str(output_dir),
                "status": "completed",
            }

            await repo.update(
                job_id,
                status=JobStatus.COMPLETED.value,
                completed_at=datetime.now(timezone.utc),
                summary=result,
                progress=100.0,
            )
            await session.commit()
            logger.info("Process job %s completed", job_id)

            webhook_url = job.webhook_url
            if webhook_url:
                await webhook_service.send_job_completed(
                    webhook_url=webhook_url,
                    job_id=job_id,
                    status=JobStatus.COMPLETED,
                    result=result,
                )

            return result

        except Exception as exc:
            error_msg = str(exc)
            await repo.update(
                job_id,
                status=JobStatus.FAILED.value,
                completed_at=datetime.now(timezone.utc),
                error_message=error_msg,
            )
            await session.commit()
            logger.error(
                "Process job %s failed: %s", job_id, error_msg, exc_info=True
            )

            webhook_url = job.webhook_url
            if webhook_url:
                await webhook_service.send_job_failed(
                    webhook_url=webhook_url,
                    job_id=job_id,
                    error_message=error_msg,
                )

            return {"error": error_msg}


class WorkerSettings:
    """ARQ worker configuration.

    Start the worker with:
        arq api.workers.scrape_worker.WorkerSettings
    """

    functions = [run_scrape_job, run_process_job]
    redis_settings = None  # Will use default localhost:6379

    # Job settings
    max_jobs = 5
    job_timeout = 1800  # 30 minutes max per job
    keep_result = 86400  # Keep results for 24 hours
