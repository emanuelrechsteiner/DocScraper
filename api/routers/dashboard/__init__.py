"""Dashboard API endpoints for the Parsify developer console.

All endpoints require Clerk JWT authentication via the
``get_dashboard_user`` dependency (see ``api.middleware.clerk_auth``).

Split into submodules (profile/keys/usage/jobs/billing) to stay under the
project's per-file line-length guideline — each covers one concern from
``dashboard/app/hooks/use-parsify.ts``. This module only assembles them
into the single ``router`` that ``api.app.create_app`` mounts at
``/api/v1/dashboard``.

Fix 2 (2026-07 hardening): ``enforce_dashboard_rate_limit`` is added here,
at the top level, so it applies to every dashboard route — including
``POST /scrape`` (jobs.py), which previously had no rate limit or usage
tracking at all despite starting real, billable scrape jobs (see
api/middleware/rate_limit.py and api/middleware/usage.py for the mechanism;
the accompanying fix report for the full rationale).
"""

from fastapi import APIRouter, Depends

from ...middleware.rate_limit import enforce_dashboard_rate_limit
from . import billing, jobs, keys, profile, results, usage

router = APIRouter(
    prefix="/dashboard",
    tags=["dashboard"],
    dependencies=[Depends(enforce_dashboard_rate_limit)],
)

router.include_router(profile.router)
router.include_router(keys.router)
router.include_router(usage.router)
router.include_router(jobs.router)
router.include_router(results.router)
router.include_router(billing.router)
