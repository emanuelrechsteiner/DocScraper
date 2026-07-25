"""Dashboard API-key management — closes the API-key bootstrap gap (ADR-008).

After the API-key-auth hardening, ``POST /auth/keys`` itself requires an
existing valid key, leaving no in-band way for a brand-new registrant to
obtain their first credential (see the docstring on
``api.routers.auth.create_api_key``). ADR-008 resolves this by minting keys
from the Clerk-authenticated dashboard instead: identity comes from the
verified Clerk session, never from a caller-supplied key or user_id, so this
surface cannot be used to mint a key for an arbitrary account.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import User
from ...db.repositories import APIKeyRepository
from ...db.session import get_db_session
from ...middleware.clerk_auth import get_dashboard_user
from ...models.dashboard_schemas import APIKeyPublic, DashboardCreateKeyResponse
from ...models.schemas import APIKeyCreateRequest, APIResponse, MetaResponse

# Router-wide auth: every route on this router requires a valid Clerk
# session, so a future endpoint added here can't accidentally ship
# unauthenticated.
router = APIRouter(tags=["dashboard"], dependencies=[Depends(get_dashboard_user)])


@router.post("/keys", response_model=APIResponse, status_code=201)
async def create_dashboard_api_key(
    request: APIKeyCreateRequest,
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Create a new API key for the authenticated dashboard user.

    Works for a brand-new user's very first key as well as any subsequent
    one. The full key is returned ONLY in this response — it cannot be
    retrieved again.

    Args:
        request: Key name/label.
        user: Clerk-resolved dashboard user — the key is created for this
            user, never a client-supplied user ID.
        db: Injected async database session.

    Returns:
        APIResponse wrapping DashboardCreateKeyResponse with the full key.
    """
    key_repo = APIKeyRepository(db)
    key_data, raw_key = await key_repo.create(user_id=user.user_id, name=request.name)

    return APIResponse(
        data=DashboardCreateKeyResponse(
            key=APIKeyPublic(
                key_id=key_data.key_id,
                name=key_data.name,
                prefix=key_data.prefix,
                is_active=key_data.is_active,
                created_at=key_data.created_at,
            ),
            raw_key=raw_key,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.get("/keys", response_model=APIResponse)
async def list_dashboard_api_keys(
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """List all API keys owned by the authenticated dashboard user.

    Full keys are never returned — only prefix and metadata.

    Args:
        user: Clerk-resolved dashboard user — scopes the listing.
        db: Injected async database session.

    Returns:
        APIResponse wrapping a bare list of APIKeyPublic entries (matches
        the dashboard's ``ApiKey[]`` expectation, unlike the API-key
        surface's ``APIKeyListResponse`` envelope).
    """
    key_repo = APIKeyRepository(db)
    keys = await key_repo.list_for_user(user.user_id)

    return APIResponse(
        data=[
            APIKeyPublic(
                key_id=k.key_id,
                name=k.name,
                prefix=k.prefix,
                is_active=k.is_active,
                created_at=k.created_at,
            ).model_dump(mode="json")
            for k in keys
        ],
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.delete("/keys/{key_id}", response_model=APIResponse)
async def revoke_dashboard_api_key(
    key_id: str,
    user: User = Depends(get_dashboard_user),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Revoke an API key owned by the authenticated dashboard user.

    Args:
        key_id: The key to revoke.
        user: Clerk-resolved dashboard user — only keys owned by this user
            may be revoked.
        db: Injected async database session.

    Returns:
        APIResponse confirming revocation.

    Raises:
        HTTPException: 404 if the key does not exist or is not owned by
            *user* (a mismatch is reported identically to "not found").
    """
    key_repo = APIKeyRepository(db)
    success = await key_repo.revoke(key_id=key_id, user_id=user.user_id)
    if not success:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "KEY_NOT_FOUND",
                "message": f"Key {key_id} not found or not owned by user",
            },
        )

    return APIResponse(
        data={"key_id": key_id, "status": "revoked"},
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )
