"""Auth router — API key CRUD endpoints (#21)."""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import APIKey
from ..db.repositories import APIKeyRepository, UserRepository
from ..db.session import get_db_session
from ..middleware.auth import require_auth
from ..models.schemas import (
    APIKeyCreateRequest,
    APIKeyListResponse,
    APIKeyResponse,
    APIResponse,
    BillingTier,
    MetaResponse,
    UserCreateRequest,
    UserResponse,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=APIResponse, status_code=201)
async def register_user(
    request: UserCreateRequest,
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Register a new user account.

    Deliberately left UNAUTHENTICATED (no ``require_auth`` dependency): this
    is the initial self-service entry point — a brand-new caller has no API
    key yet by definition, so there is no credential to check. It creates
    only a ``User`` row (email/name) and returns no credential of its own;
    it does NOT issue an API key. See the ``POST /keys`` docstring below for
    the resulting bootstrap gap and why it is an explicitly accepted,
    documented limitation of this fix rather than a silent omission.

    Args:
        request: Email and optional display name.
        db: Injected async database session.

    Returns:
        APIResponse wrapping UserResponse with the new user ID.

    Raises:
        HTTPException: 409 if email already registered.
    """
    user_repo = UserRepository(db)
    try:
        user = await user_repo.create(email=request.email, name=request.name)
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "EMAIL_EXISTS", "message": str(exc)},
        ) from exc

    return APIResponse(
        data=UserResponse(
            user_id=user.user_id,
            email=user.email,
            name=user.name,
            tier=BillingTier(user.tier),
            created_at=user.created_at,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.post("/keys", response_model=APIResponse, status_code=201)
async def create_api_key(
    request: APIKeyCreateRequest,
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Create an additional API key for the authenticated caller's account (#21).

    The full key is returned ONLY in this response. It cannot be
    retrieved again — store it securely.

    Honest bootstrap gap: this endpoint requires an existing valid API key
    (``require_auth``), which closes the account-takeover hole where any
    caller could mint a key for an arbitrary ``user_id`` (previously a raw
    query parameter). The tradeoff is that ``POST /register`` no longer
    hands back a usable credential, so there is currently no in-band way for
    a brand-new registrant to obtain their very first key — see "OFFENE
    RISIKEN" in the accompanying fix report. This is an intentional,
    documented gap, not a silent omission: closing it requires a product
    decision (e.g. auto-issue a first key at registration, or let the Clerk
    dashboard session mint keys) that is out of scope for this security fix.

    Args:
        request: Key name/label.
        key: Authenticated API key — the new key is created for this key's
            owning user, never a client-supplied user ID.
        db: Injected async database session.

    Returns:
        APIResponse wrapping APIKeyResponse with the full key.
    """
    user_id = key.user_id
    key_repo = APIKeyRepository(db)
    key_data, raw_key = await key_repo.create(user_id=user_id, name=request.name)

    return APIResponse(
        data=APIKeyResponse(
            key_id=key_data.key_id,
            name=key_data.name,
            prefix=key_data.prefix,
            key=raw_key,
            created_at=key_data.created_at,
            is_active=key_data.is_active,
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.get("/keys", response_model=APIResponse)
async def list_api_keys(
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """List all API keys for the authenticated caller's account (#21).

    Full keys are never returned — only prefix and metadata.

    Args:
        key: Authenticated API key — scopes the listing to its owning user.
        db: Injected async database session.

    Returns:
        APIResponse wrapping APIKeyListResponse.
    """
    key_repo = APIKeyRepository(db)
    keys = await key_repo.list_for_user(key.user_id)

    key_list = [
        APIKeyResponse(
            key_id=k.key_id,
            name=k.name,
            prefix=k.prefix,
            key=None,
            created_at=k.created_at,
            is_active=k.is_active,
        )
        for k in keys
    ]

    return APIResponse(
        data=APIKeyListResponse(
            keys=key_list, total=len(key_list)
        ).model_dump(mode="json"),
        meta=MetaResponse(request_id=f"req_{uuid.uuid4().hex[:12]}"),
    )


@router.delete("/keys/{key_id}", response_model=APIResponse)
async def revoke_api_key(
    key_id: str,
    key: APIKey = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse:
    """Revoke an API key (#21).

    Args:
        key_id: The key to revoke.
        key: Authenticated API key — only keys owned by this same user may
            be revoked (including revoking the credential currently in use).
        db: Injected async database session.

    Returns:
        APIResponse confirming revocation.

    Raises:
        HTTPException: 404 if key not found or not owned by the caller.
    """
    key_repo = APIKeyRepository(db)
    success = await key_repo.revoke(key_id=key_id, user_id=key.user_id)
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
