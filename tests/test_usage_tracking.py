"""Tests for shared user-level usage tracking (Fix 2) and the Redis-backed
counting / fail-loud degradation behaviour (Fix 3).

Fix 2 covers the gap where Clerk-authenticated dashboard requests (e.g.
``POST /api/v1/dashboard/scrape``) were neither rate-limited nor counted at
all, because the usage/rate-limit subsystem was API-key-only. Both auth
surfaces now resolve to, and are billed against, the same ``User.user_id``
(ADR-008), via ``api.middleware.rate_limit``'s enforcement dependencies and
``api.middleware.usage.UsageTrackingMiddleware``.

Fix 3 covers ``api.services.usage.UsageService``'s move to a Redis-backed
hourly counter (for correctness across multiple worker processes), with an
explicitly logged — never silent — degradation to an in-process counter
when Redis is unreachable.

Fix 4 covers ``pages_scraped`` being structurally always zero: it was only
ever known at HTTP-request time (via ``record()``, called from
``UsageTrackingMiddleware``), never once the worker actually finished
scraping. ``TestWorkerRecordsPageUsage`` below runs a job through the real
``api.workers.scrape_worker.run_scrape_job`` path (with only the
network/Playwright-touching ``ScraperService.start_scrape`` mocked) and
proves the completed job's page count reaches the owning user's usage
summary — for both the dashboard-owned and API-key-owned job shapes.
"""

from __future__ import annotations

import ipaddress
import logging
from pathlib import Path
from uuid import uuid4

import fakeredis
import pytest
import pytest_asyncio
import redis.exceptions
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from api.app import create_app
from api.db.models import Base, User
from api.db.repositories import APIKeyRepository, JobRepository, UserRepository
from api.db.session import get_db_session
from api.middleware.clerk_auth import get_dashboard_user
from api.models.schemas import BillingTier
from api.services.scraper_service import ScraperService
from api.services.usage import TIER_LIMITS, UsageService, usage_service
from api.workers.scrape_worker import run_scrape_job


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fake_redis_backend(monkeypatch: pytest.MonkeyPatch) -> fakeredis.FakeRedis:
    """See tests/test_rate_limiting.py for rationale (duplicated here since
    fixtures are not shared across test modules without conftest.py)."""
    fake_client = fakeredis.FakeRedis()
    monkeypatch.setattr(usage_service, "_redis_client", fake_client)
    monkeypatch.setattr(usage_service, "_redis_client_attempted", True)
    monkeypatch.setattr(usage_service, "redis_degraded_hits", 0)
    monkeypatch.setattr(usage_service, "last_redis_error", None)
    return fake_client


@pytest.fixture(autouse=True)
def _mock_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """See tests/test_rate_limiting.py for rationale."""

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


@pytest_asyncio.fixture
async def dashboard_user(db_session: AsyncSession) -> User:
    """A Clerk-resolved dashboard user, provisioned directly via the repository."""
    user_repo = UserRepository(db_session)
    user = await user_repo.get_or_create_by_clerk_id(
        clerk_user_id=f"clerk_{uuid4().hex[:10]}",
        email=f"dash-{uuid4().hex[:10]}@example.com",
        email_is_verified=True,
    )
    await db_session.commit()
    return user


@pytest_asyncio.fixture
async def dashboard_client(app_with_db, dashboard_user: User):
    """Async client pre-authenticated as ``dashboard_user`` via dependency override.

    Mirrors the established pattern in tests/test_dashboard_api.py.
    """

    async def override_dashboard_user() -> User:
        return dashboard_user

    app_with_db.dependency_overrides[get_dashboard_user] = override_dashboard_user
    transport = ASGITransport(app=app_with_db)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


# ---------------------------------------------------------------------------
# Fix 2(c) — a dashboard-started job is recorded under the same user
# ---------------------------------------------------------------------------


class TestDashboardUsageSharesUserIdentity:
    @pytest.mark.asyncio
    async def test_dashboard_scrape_job_recorded_under_same_user(
        self, dashboard_client: AsyncClient, dashboard_user: User
    ) -> None:
        """A job started via POST /dashboard/scrape shows up in that same
        user's usage tracking — previously it was not tracked at all
        (api/middleware/usage.py only recorded API-key-authenticated
        requests)."""
        assert usage_service.get_hourly_count(dashboard_user.user_id) == 0

        response = await dashboard_client.post(
            "/api/v1/dashboard/scrape",
            json={"url": "https://docs.example.com"},
        )
        assert response.status_code == 202

        assert usage_service.get_hourly_count(dashboard_user.user_id) == 1

    @pytest.mark.asyncio
    async def test_dashboard_and_api_key_share_one_quota(
        self,
        dashboard_client: AsyncClient,
        dashboard_user: User,
        app_with_db,
        db_session: AsyncSession,
    ) -> None:
        """A user's dashboard activity and their API key draw from ONE
        shared hourly quota (ADR-008 / Fix 2) — not two independent ones.

        Saturate the free-tier limit purely through dashboard-originated
        requests, then prove an API key belonging to the SAME user is
        already blocked, with no API-key traffic of its own at all.
        """
        limit = TIER_LIMITS[BillingTier.FREE]["requests_per_hour"]

        # Fast, direct pre-seed (avoids `limit` real HTTP round trips) —
        # equivalent in effect to `limit` real POST /dashboard/scrape calls,
        # since both funnel into the same usage_service.record() call.
        for _ in range(limit):
            usage_service.record(
                endpoint="/api/v1/dashboard/scrape",
                method="POST",
                status_code=202,
                response_time_ms=5.0,
                key_id=dashboard_user.user_id,
            )

        key_repo = APIKeyRepository(db_session)
        _, raw_key = await key_repo.create(dashboard_user.user_id, "shared-quota-probe")
        await db_session.commit()

        transport = ASGITransport(app=app_with_db)
        headers = {"Authorization": f"Bearer {raw_key}"}
        async with AsyncClient(
            transport=transport, base_url="http://test", headers=headers
        ) as ac:
            response = await ac.post(
                "/api/v1/scrape", json={"url": "https://docs.example.com"}
            )

        assert response.status_code == 429


# ---------------------------------------------------------------------------
# Fix 3 — Redis-backed counting, with explicit (never silent) degradation
# ---------------------------------------------------------------------------


class _BrokenPipeline:
    """Mimics a redis-py pipeline whose queued commands fail at execute()."""

    def incr(self, *_args, **_kwargs) -> "_BrokenPipeline":
        return self

    def expire(self, *_args, **_kwargs) -> "_BrokenPipeline":
        return self

    def execute(self) -> None:
        raise redis.exceptions.ConnectionError("simulated Redis outage")


class _BrokenRedisClient:
    """Mimics a redis-py client that is unreachable for every operation."""

    def pipeline(self) -> _BrokenPipeline:
        return _BrokenPipeline()

    def get(self, *_args, **_kwargs) -> None:
        raise redis.exceptions.ConnectionError("simulated Redis outage")


class TestRedisBackedUsageCounting:
    def test_hourly_count_uses_redis_when_available(self) -> None:
        """Counting genuinely goes through Redis, not just the in-process
        fallback — verified by inspecting the fake Redis store directly."""
        fake_client = fakeredis.FakeRedis()
        svc = UsageService(redis_client=fake_client)
        identity = f"user_{uuid4().hex[:10]}"

        for _ in range(7):
            svc.record("/api/v1/scrape", "POST", 202, 10.0, key_id=identity)

        assert svc.get_hourly_count(identity) == 7
        # Prove it came from Redis: exactly one matching key exists there.
        matching_keys = fake_client.keys(f"parsify:usage:hourly:{identity}:*")
        assert len(matching_keys) == 1
        assert int(fake_client.get(matching_keys[0])) == 7
        assert svc.redis_degraded_hits == 0

    def test_check_rate_limit_and_overage_work_against_redis_backend(self) -> None:
        """check_rate_limit/check_overage (Fix 1's blocking primitives) are
        actually exercised end-to-end against the Redis-backed counter."""
        fake_client = fakeredis.FakeRedis()
        svc = UsageService(redis_client=fake_client)
        identity = f"user_{uuid4().hex[:10]}"
        limit = TIER_LIMITS[BillingTier.FREE]["requests_per_hour"]

        for _ in range(limit):
            svc.record("/api/v1/scrape", "POST", 202, 10.0, key_id=identity)

        allowed, remaining = svc.check_rate_limit(identity, BillingTier.FREE)
        assert allowed is False
        assert remaining == 0

        overage = svc.check_overage(identity, BillingTier.FREE)
        assert overage["is_over_soft"] is False  # exactly at 100%, not >=120%
        assert overage["usage_percentage"] == 100.0

    def test_redis_unavailable_degrades_explicitly_not_silently(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A Redis outage falls back to an in-process counter, but this is
        observable (logged + counted), never a silent pass-through."""
        svc = UsageService(redis_client=_BrokenRedisClient())
        identity = f"user_{uuid4().hex[:10]}"

        assert svc.redis_degraded_hits == 0
        assert svc.last_redis_error is None

        with caplog.at_level(logging.ERROR, logger="api.services.usage"):
            svc.record("/api/v1/scrape", "POST", 202, 10.0, key_id=identity)
            count = svc.get_hourly_count(identity)

        # The request is still counted correctly (in-process fallback)...
        assert count == 1
        # ...but the degradation is explicit and observable, not silent.
        assert svc.redis_degraded_hits >= 1
        assert svc.last_redis_error is not None
        assert "simulated Redis outage" in svc.last_redis_error
        assert any(
            "Redis backend unreachable" in record.message for record in caplog.records
        )

    def test_rate_limit_still_enforced_during_redis_outage(self) -> None:
        """Fail-loud does not mean fail-open on enforcement: a caller who
        already exceeded their limit stays blocked even while Redis is
        down, because the in-process fallback holds the same running
        count the writes have been degrading into all along."""
        svc = UsageService(redis_client=_BrokenRedisClient())
        identity = f"user_{uuid4().hex[:10]}"
        limit = TIER_LIMITS[BillingTier.FREE]["requests_per_hour"]

        for _ in range(limit):
            svc.record("/api/v1/scrape", "POST", 202, 10.0, key_id=identity)

        allowed, remaining = svc.check_rate_limit(identity, BillingTier.FREE)
        assert allowed is False
        assert remaining == 0
        assert svc.redis_degraded_hits > 0


# ---------------------------------------------------------------------------
# Fix 3 — startup fail-loud check
# ---------------------------------------------------------------------------


class _FakeAsyncRedisClient:
    """Minimal stand-in for redis.asyncio.Redis's ping()/aclose() surface."""

    def __init__(self, *, should_fail: bool) -> None:
        self._should_fail = should_fail

    async def ping(self) -> bool:
        if self._should_fail:
            raise ConnectionError("simulated: no Redis server listening")
        return True

    async def aclose(self) -> None:
        return None


class TestStartupFailsLoudWithoutRedis:
    @pytest.mark.asyncio
    async def test_refuses_to_start_when_redis_is_unreachable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fix 3: boots must fail loud, not silently serve traffic with
        rate limiting disabled. The client is faked as unreachable because
        CI runs a real Redis service on settings.redis_url."""
        from api.app import _verify_redis_reachable_or_fail

        monkeypatch.setattr(
            "redis.asyncio.from_url",
            lambda *a, **kw: _FakeAsyncRedisClient(should_fail=True),
        )
        with pytest.raises(RuntimeError, match="Redis"):
            await _verify_redis_reachable_or_fail()

    @pytest.mark.asyncio
    async def test_starts_cleanly_when_redis_is_reachable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The same check does not raise when Redis responds to PING."""
        from api.app import _verify_redis_reachable_or_fail

        monkeypatch.setattr(
            "redis.asyncio.from_url",
            lambda *a, **kw: _FakeAsyncRedisClient(should_fail=False),
        )
        await _verify_redis_reachable_or_fail()  # must not raise


# ---------------------------------------------------------------------------
# Fix 4 — pages_scraped was structurally always zero; the worker now
# attributes a completed job's page count to the owning user's usage bucket
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def worker_db(monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
    """Bind ``api.workers.scrape_worker``'s ``async_session_factory()`` to a
    shared in-memory SQLite DB, and yield a session for test setup.

    ``run_scrape_job`` runs outside any FastAPI request and creates its OWN
    database session via the module-level ``async_session_factory()`` — it
    does not accept an injected session the way route handlers do. A plain
    ``sqlite+aiosqlite:///:memory:`` engine gives every new connection a
    fresh, empty database, which would make the worker's own session blind
    to rows this fixture creates. ``StaticPool`` keeps every connection
    (this fixture's setup session AND the worker's own session) on the same
    shared in-memory database instead — mirrors the ``db_session`` fixture
    in ``tests/conftest.py`` plus the ``StaticPool`` addition needed for
    cross-session visibility.
    """
    import json as _json

    from sqlalchemy.dialects import sqlite as _sqlite_dialect

    if not hasattr(_sqlite_dialect.base.SQLiteTypeCompiler, "visit_JSONB"):
        _sqlite_dialect.base.SQLiteTypeCompiler.visit_JSONB = (  # type: ignore[attr-defined]
            lambda self, type_, **kw: "TEXT"
        )

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        json_serializer=_json.dumps,
        json_deserializer=_json.loads,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("api.workers.scrape_worker.async_session_factory", lambda: maker)

    async with maker() as session:
        yield session
        await session.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def _fake_start_scrape(pages_scraped: int, pages_failed: int = 0):
    """Build a fake ``ScraperService.start_scrape`` matching the real
    method's return shape, without touching the network or Playwright."""

    async def _fake(
        self: ScraperService,
        url: str,
        max_pages: int = 100,
        job_id: str | None = None,
    ) -> dict[str, object]:
        return {
            "pages_scraped": pages_scraped,
            "pages_failed": pages_failed,
            "output_dir": f"/tmp/fake-scrape-output/{job_id}",
            "visited_urls": [f"{url}/page-{i}" for i in range(pages_scraped)],
            "failed_urls": [f"{url}/bad-{i}" for i in range(pages_failed)],
        }

    return _fake


class TestWorkerRecordsPageUsage:
    """Regression tests for Fix 4.

    See ``api.services.usage.UsageService.record_job_pages`` and
    ``api.workers.scrape_worker._resolve_billing_user_id`` for the
    production code these exercise.
    """

    @pytest.mark.asyncio
    async def test_dashboard_job_completion_records_pages_for_owning_user(
        self,
        worker_db: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A dashboard-owned job (``owner_user_id``) that completes
        attributes its ``pages_scraped`` count to that same user's usage
        summary — previously ALWAYS zero regardless of how much scraping
        actually happened, since no code path ever passed a non-zero
        ``pages_count`` into ``UsageService.record()``."""
        monkeypatch.chdir(tmp_path)  # keep ScraperService()'s default output
        # dir out of the repo working tree — start_scrape itself is mocked
        # below, but ScraperService.__init__ still really creates its
        # output_base_dir.

        user_repo = UserRepository(worker_db)
        user = await user_repo.create(f"worker-dash-{uuid4().hex[:8]}@example.com")
        job_repo = JobRepository(worker_db)
        job = await job_repo.create(
            url="https://docs.example.com",
            owner_user_id=user.user_id,
        )
        await worker_db.commit()

        monkeypatch.setattr(
            ScraperService,
            "start_scrape",
            _fake_start_scrape(pages_scraped=12, pages_failed=2),
        )

        pre_summary = usage_service.get_summary(user.user_id, BillingTier.FREE)
        assert pre_summary["pages_scraped"] == 0

        result = await run_scrape_job(ctx={}, job_id=job.job_id)
        assert result["pages_scraped"] == 12

        summary = usage_service.get_summary(user.user_id, BillingTier.FREE)
        # Exactly the successfully-scraped count (12), never pages_failed
        # (2) folded in — see record_job_pages' docstring for why.
        assert summary["pages_scraped"] == 12

    @pytest.mark.asyncio
    async def test_api_key_job_completion_records_pages_for_owning_user(
        self,
        worker_db: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """An API-key-owned job (``owner_key_id`` only, no ``owner_user_id``)
        resolves to the SAME billing identity (``User.user_id``) enforcement
        already uses for that key — not the raw ``key_id`` — proving the
        dashboard and API-key surfaces share one usage bucket for pages,
        exactly as they already do for request-count enforcement (ADR-008)."""
        monkeypatch.chdir(tmp_path)

        user_repo = UserRepository(worker_db)
        user = await user_repo.create(f"worker-key-{uuid4().hex[:8]}@example.com")
        key_repo = APIKeyRepository(worker_db)
        api_key, _raw_key = await key_repo.create(user.user_id, "worker-test-key")
        job_repo = JobRepository(worker_db)
        job = await job_repo.create(
            url="https://docs.example.com",
            owner_key_id=api_key.key_id,
        )
        await worker_db.commit()

        monkeypatch.setattr(
            ScraperService, "start_scrape", _fake_start_scrape(pages_scraped=5)
        )

        await run_scrape_job(ctx={}, job_id=job.job_id)

        summary = usage_service.get_summary(user.user_id, BillingTier.FREE)
        assert summary["pages_scraped"] == 5

    @pytest.mark.asyncio
    async def test_failed_job_does_not_silently_book_zero_pages(
        self,
        worker_db: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A job that raises before completion is NOT recorded as "0 pages
        scraped" through record_job_pages — the worker has no reliable
        partial-progress count once ScraperService.start_scrape raises, so
        per fail-loud.md it must not guess. The gap is instead observable
        via an explicit log line."""
        monkeypatch.chdir(tmp_path)

        user_repo = UserRepository(worker_db)
        user = await user_repo.create(f"worker-fail-{uuid4().hex[:8]}@example.com")
        job_repo = JobRepository(worker_db)
        job = await job_repo.create(
            url="https://docs.example.com",
            owner_user_id=user.user_id,
        )
        await worker_db.commit()

        async def _boom(
            self: ScraperService,
            url: str,
            max_pages: int = 100,
            job_id: str | None = None,
        ) -> dict[str, object]:
            raise RuntimeError("simulated scraper crash mid-run")

        monkeypatch.setattr(ScraperService, "start_scrape", _boom)

        with caplog.at_level(logging.INFO, logger="api.workers.scrape_worker"):
            result = await run_scrape_job(ctx={}, job_id=job.job_id)

        assert "error" in result
        summary = usage_service.get_summary(user.user_id, BillingTier.FREE)
        assert summary["pages_scraped"] == 0
        assert any(
            "intentionally left unrecorded" in record.message
            for record in caplog.records
        )
