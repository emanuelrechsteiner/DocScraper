"""Dashboard profile endpoint — GET /api/v1/dashboard/me."""

import uuid

from fastapi import APIRouter, Depends

from ...db.models import User
from ...middleware.clerk_auth import get_dashboard_user
from ...models.dashboard_schemas import DashboardUserResponse
from ...models.schemas import APIResponse, MetaResponse

router = APIRouter(tags=["dashboard"])


@router.get("/me", response_model=APIResponse)
async def get_current_user(user: User = Depends(get_dashboard_user)) -> APIResponse:
    """Return the authenticated dashboard user's profile.

    Args:
        user: Clerk-resolved dashboard user.

    Returns:
        APIResponse wrapping a DashboardUserResponse.
    """
    return APIResponse(
        data=DashboardUserResponse(
            user_id=user.user_id,
            email=user.email,
            name=user.name,
            tier=user.tier,
            clerk_user_id=user.clerk_user_id,
            stripe_customer_id=user.stripe_customer_id,
            created_at=user.created_at,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
