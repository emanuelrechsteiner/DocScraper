"""Dashboard API endpoints for the Parsify developer console.

All endpoints require Clerk JWT authentication via the
``get_dashboard_user`` dependency (see ``api.middleware.clerk_auth``).

Split into submodules (profile/keys/usage/jobs/billing) to stay under the
project's per-file line-length guideline — each covers one concern from
``dashboard/app/hooks/use-parsify.ts``. This module only assembles them
into the single ``router`` that ``api.app.create_app`` mounts at
``/api/v1/dashboard``.
"""

from fastapi import APIRouter

from . import billing, jobs, keys, profile, results, usage

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

router.include_router(profile.router)
router.include_router(keys.router)
router.include_router(usage.router)
router.include_router(jobs.router)
router.include_router(results.router)
router.include_router(billing.router)
