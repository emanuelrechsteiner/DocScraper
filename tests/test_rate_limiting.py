"""Tests for tier-based rate limiting (Fix 1) and body size limits (Fix 4).

Fix 1 covers ``api/middleware/rate_limit.py``: the caller's tier-based
hourly limit is now enforced against the *verified* identity (never a raw,
unverified Bearer value) via ``enforce_api_key_rate_limit`` /
``enforce_dashboard_rate_limit``, using ``api.services.usage.usage_service``
(Redis-backed, see that module's docstring) as the counter.

Fix 4 covers ``api/middleware/body_limit.py``: oversized request bodies are
rejected with 413 before authentication or JSON parsing run, with a larger,
distinct limit for the Stripe webhook path.

All tests use an in-memory SQLite database via the ``app_with_db`` fixture
(mirrors ``tests/test_api.py``) and a ``fakeredis``-backed
``usage_service`` so the Redis-dependent counting logic in Fix 1/3 is
exercised deterministically without a real Redis server.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from uuid import uuid4

import fakeredis
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.app import create_app
from api.config import settings
from api.db.repositories import APIKeyRepository, UserRepository
from api.db.session import get_db_session
from api.services.usage import TIER_LIMITS, usage_service
from api.models.schemas import BillingTier


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fake_redis_backend(monkeypatch: pytest.MonkeyPatch) -> fakeredis.FakeRedis:
    """Back the ``usage_service`` singleton with a deterministic fake Redis.

    Without this, the singleton would lazily attempt a real
    ``redis.Redis.from_url(settings.redis_url)`` against a server that does
    not exist in this test environment, and (correctly, per Fix 3) degrade
    to the in-process counter for every call. That fallback happens to
    implement the same counting semantics, so most assertions below would
    still pass — but this fixture exercises the actual Redis-backed code
    path Fix 3 introduces, and keeps every test isolated from state any
    other test module may have left in the singleton's in-process dicts.
    """
    fake_client = fakeredis.FakeRedis()
    monkeypatch.setattr(usage_service, "_redis_client", fake_client)
    monkeypatch.setattr(usage_service, "_redis_client_attempted", True)
    monkeypatch.setattr(usage_service, "redis_degraded_hits", 0)
    monkeypatch.setattr(usage_service, "last_redis_error", None)
    return fake_client


@pytest.fixture(autouse=True)
def _mock_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub SSRF-guard DNS resolution so tests never hit the network.

    Mirrors the identical fixture in tests/test_api.py — duplicated here
    because pytest fixtures are not shared across test modules unless
    defined in conftest.py (which is out of this fix's file ownership).
    """

    def _fake_resolve_all(hostname: str) -> list:
        try:
            return [ipaddress.ip_address(hostname)]
        except ValueError:
            return [ipaddress.ip_address("93.184.216.34")]

    monkeypatch.setattr("api.security.url_guard._resolve_all", _fake_resolve_all)


@pytest_asyncio.fixture
async def app_with_db(db_session: AsyncSession):
    """FastAPI application with get_db_session overridden to in-memory SQLite."""
    application = create_app()

    async def override_get_db():
        yield db_session

    application.dependency_overrides[get_db_session] = override_get_db
    yield application


@dataclass
class TierKey:
    """A user + API key provisioned directly via the repositories for tests."""

    user_id: str
    key_id: str
    raw_key: str
    tier: str


async def _provision_key(db_session: AsyncSession, tier: str) -> TierKey:
    """Create a user on *tier* with one active API key, bypassing HTTP."""
    user_repo = UserRepository(db_session)
    user = await user_repo.create(
        email=f"{tier}-{uuid4().hex[:10]}@example.com", tier=tier
    )
    key_repo = APIKeyRepository(db_session)
    api_key, raw_key = await key_repo.create(user_id=user.user_id, name=tier)
    await db_session.commit()
    return TierKey(user_id=user.user_id, key_id=api_key.key_id, raw_key=raw_key, tier=tier)


def _client_for(app_with_db, raw_key: str) -> AsyncClient:
    transport = ASGITransport(app=app_with_db)
    headers = {"Authorization": f"Bearer {raw_key}"}
    return AsyncClient(transport=transport, base_url="http://test", headers=headers)


def _saturate(identity: str, count: int) -> None:
    """Directly record *count* prior hits for *identity* (fast, no HTTP)."""
    for _ in range(count):
        usage_service.record(
            endpoint="/api/v1/scrape",
            method="POST",
            status_code=202,
            response_time_ms=5.0,
            key_id=identity,
        )


# ---------------------------------------------------------------------------
# Fix 1(a) — rotating fake Bearer tokens can no longer bypass the limit
# ---------------------------------------------------------------------------


class TestFakeBearerTokensDoNotBypassLimit:
    @pytest.mark.asyncio
    async def test_rotating_invalid_tokens_are_all_rejected(
        self, app_with_db, db_session: AsyncSession
    ) -> None:
        """Every request using a made-up Bearer value is rejected with 401
        before it can reach — let alone create — any rate-limit bucket.

        Pre-fix, ``_get_key_from_request`` derived the rate-limit bucket
        from the raw, unverified header value, so a caller could reset
        their own bucket every request by inventing a new fake token. That
        is now structurally impossible: the bucket key is the *verified*
        ``User.user_id`` resolved by ``require_auth``, which never runs
        (and never yields an identity) for an unverifiable token.
        """
        transport = ASGITransport(app=app_with_db)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            for _ in range(10):
                response = await ac.post(
                    "/api/v1/scrape",
                    json={"url": "https://docs.example.com"},
                    headers={"Authorization": f"Bearer fake_{uuid4().hex}"},
                )
                assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_fake_token_attempts_never_consume_a_real_budget(
        self, app_with_db, db_session: AsyncSession
    ) -> None:
        """Fake-token attempts leave a real caller's own budget untouched."""
        key = await _provision_key(db_session, tier="free")

        transport = ASGITransport(app=app_with_db)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            for _ in range(5):
                resp = await ac.post(
                    "/api/v1/scrape",
                    json={"url": "https://docs.example.com"},
                    headers={"Authorization": f"Bearer fake_{uuid4().hex}"},
                )
                assert resp.status_code == 401

        async with _client_for(app_with_db, key.raw_key) as ac:
            real_resp = await ac.post(
                "/api/v1/scrape", json={"url": "https://docs.example.com"}
            )
            assert real_resp.status_code == 202

        # Only the ONE real, successful call was ever counted — the 5 fake
        # attempts created no buckets and consumed no quota.
        assert usage_service.get_hourly_count(key.user_id) == 1


# ---------------------------------------------------------------------------
# Fix 1(b) — Pro tier allows more requests per hour than Free tier
# ---------------------------------------------------------------------------


class TestTierDifferentiatedLimits:
    @pytest.mark.asyncio
    async def test_pro_tier_allows_more_requests_than_free_tier(
        self, app_with_db, db_session: AsyncSession
    ) -> None:
        """At an identical prior usage count, Free is blocked, Pro is not."""
        free_key = await _provision_key(db_session, tier="free")
        pro_key = await _provision_key(db_session, tier="pro")

        free_limit = TIER_LIMITS[BillingTier.FREE]["requests_per_hour"]
        pro_limit = TIER_LIMITS[BillingTier.PRO]["requests_per_hour"]
        assert pro_limit > free_limit  # sanity: the fixture assumption holds

        # Both callers arrive at the SAME absolute usage count (the free
        # tier's own ceiling) — proving the differentiation comes from the
        # resolved tier, not from separately-sized pre-seeding.
        _saturate(free_key.user_id, free_limit)
        _saturate(pro_key.user_id, free_limit)

        async with _client_for(app_with_db, free_key.raw_key) as ac:
            free_resp = await ac.post(
                "/api/v1/scrape", json={"url": "https://docs.example.com"}
            )
        async with _client_for(app_with_db, pro_key.raw_key) as ac:
            pro_resp = await ac.post(
                "/api/v1/scrape", json={"url": "https://docs.example.com"}
            )

        assert free_resp.status_code == 429
        assert pro_resp.status_code == 202

    @pytest.mark.asyncio
    async def test_rate_limit_response_includes_retry_after_header(
        self, app_with_db, db_session: AsyncSession
    ) -> None:
        """A 429 response carries a positive-integer Retry-After header."""
        key = await _provision_key(db_session, tier="free")
        limit = TIER_LIMITS[BillingTier.FREE]["requests_per_hour"]
        _saturate(key.user_id, limit)

        async with _client_for(app_with_db, key.raw_key) as ac:
            response = await ac.post(
                "/api/v1/scrape", json={"url": "https://docs.example.com"}
            )

        assert response.status_code == 429
        assert response.json()["detail"]["code"] == "RATE_LIMIT_EXCEEDED"
        retry_after = response.headers.get("Retry-After")
        assert retry_after is not None
        assert int(retry_after) > 0

    @pytest.mark.asyncio
    async def test_request_within_limit_is_allowed(
        self, app_with_db, db_session: AsyncSession
    ) -> None:
        """A caller well under their limit is never blocked."""
        key = await _provision_key(db_session, tier="free")

        async with _client_for(app_with_db, key.raw_key) as ac:
            response = await ac.post(
                "/api/v1/scrape", json={"url": "https://docs.example.com"}
            )
        assert response.status_code == 202


# ---------------------------------------------------------------------------
# Fix 4 — request body size limit
# ---------------------------------------------------------------------------


class TestBodySizeLimit:
    @pytest.mark.asyncio
    async def test_oversized_body_rejected_with_413(
        self, app_with_db, db_session: AsyncSession
    ) -> None:
        """A body exceeding the general default limit is rejected with 413
        before authentication or JSON parsing ever run."""
        key = await _provision_key(db_session, tier="free")
        oversized = b"x" * (settings.max_request_body_bytes + 1024)

        async with _client_for(app_with_db, key.raw_key) as ac:
            response = await ac.post(
                "/api/v1/scrape",
                content=oversized,
                headers={"content-type": "application/json"},
            )

        assert response.status_code == 413
        assert response.json()["detail"]["code"] == "REQUEST_BODY_TOO_LARGE"

    @pytest.mark.asyncio
    async def test_body_within_limit_is_accepted(
        self, app_with_db, db_session: AsyncSession
    ) -> None:
        """A normal, small JSON body is never rejected for size."""
        key = await _provision_key(db_session, tier="free")

        async with _client_for(app_with_db, key.raw_key) as ac:
            response = await ac.post(
                "/api/v1/scrape", json={"url": "https://docs.example.com"}
            )
        assert response.status_code != 413

    @pytest.mark.asyncio
    async def test_stripe_webhook_path_has_a_larger_size_limit(
        self, app_with_db
    ) -> None:
        """A body between the general default and the webhook override is
        accepted (for size) on the webhook path, but rejected on a normal
        route — proving the per-path override actually applies."""
        assert settings.max_request_body_bytes < settings.max_webhook_body_bytes
        mid_size_body = b"{" + b"x" * (settings.max_request_body_bytes + 1024) + b"}"
        assert len(mid_size_body) < settings.max_webhook_body_bytes

        transport = ASGITransport(app=app_with_db)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            webhook_resp = await ac.post(
                "/api/v1/billing/webhooks",
                content=mid_size_body,
                headers={
                    "content-type": "application/json",
                    "Authorization": "",
                },
            )
            # The size gate must let it through — whatever happens next
            # (invalid/missing Stripe signature) is billing.py's concern,
            # not this middleware's.
            assert webhook_resp.status_code != 413

            scrape_resp = await ac.post(
                "/api/v1/scrape",
                content=mid_size_body,
                headers={
                    "content-type": "application/json",
                    "Authorization": "",
                },
            )
            assert scrape_resp.status_code == 413
