"""API integration tests (#23).

Tests for all Parsify REST API endpoints using httpx AsyncClient.
Covers: scrape, jobs, process, auth, billing plans, usage.

All tests use an in-memory SQLite database via the ``app_with_db`` fixture,
which overrides the ``get_db_session`` dependency.

Auth note (2026-07 security hardening): most ``/api/v1/*`` routes now
require ``Authorization: Bearer <api key>`` (see api/middleware/auth.py).
The ``client`` fixture below is pre-authenticated with a bootstrap key
(``bootstrap_key``) provisioned directly via the repositories — this
simulates the out-of-band provisioning a real deployment would need for a
user's very first key, since ``POST /auth/register`` intentionally no
longer issues one (see the docstring on ``create_api_key`` in
api/routers/auth.py for why that gap is accepted rather than silently
papered over).
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.app import create_app
from api.db.repositories import JobRepository, UserRepository, APIKeyRepository
from api.db.session import get_db_session
from api.models.schemas import JobStatus


@pytest_asyncio.fixture
async def app_with_db(db_session: AsyncSession):
    """FastAPI application with get_db_session overridden to use in-memory SQLite.

    Args:
        db_session: In-memory SQLite session from the ``db_session`` fixture.

    Yields:
        Configured FastAPI application instance.
    """
    application = create_app()

    async def override_get_db():
        yield db_session

    application.dependency_overrides[get_db_session] = override_get_db
    yield application


@dataclass
class BootstrapKey:
    """A user + API key provisioned directly via the repositories for tests."""

    user_id: str
    key_id: str
    raw_key: str


@pytest_asyncio.fixture
async def bootstrap_key(db_session: AsyncSession) -> BootstrapKey:
    """Provision a user and an active API key, bypassing the HTTP layer.

    Stands in for the real deployment's out-of-band first-key provisioning
    (see the module docstring). Using a fresh random email per call keeps
    tests that also call ``POST /auth/register`` from colliding.

    Args:
        db_session: In-memory SQLite session.

    Returns:
        ``BootstrapKey`` with the owning user_id, key_id, and raw key value.
    """
    user_repo = UserRepository(db_session)
    user = await user_repo.create(email=f"bootstrap-{uuid4().hex[:10]}@example.com")
    key_repo = APIKeyRepository(db_session)
    api_key, raw_key = await key_repo.create(user_id=user.user_id, name="bootstrap")
    await db_session.commit()
    return BootstrapKey(user_id=user.user_id, key_id=api_key.key_id, raw_key=raw_key)


@pytest_asyncio.fixture
async def client(app_with_db, bootstrap_key: BootstrapKey):
    """Async HTTP client backed by the test application, pre-authenticated.

    Most routes now require a valid API key; tests exercising the
    unauthenticated case override the ``Authorization`` header per-request
    (httpx merges per-request headers over the client defaults set here).

    Args:
        app_with_db: Application with DB session override.
        bootstrap_key: Pre-provisioned API key used as the default caller.

    Yields:
        Configured ``AsyncClient`` instance.
    """
    transport = ASGITransport(app=app_with_db)
    headers = {"Authorization": f"Bearer {bootstrap_key.raw_key}"}
    async with AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as ac:
        yield ac


@pytest.fixture(autouse=True)
def _mock_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the SSRF guard's DNS resolution so tests never hit the network.

    Per testing-quality.md, unit/integration tests must not call real
    external services — real DNS lookups for test hostnames like
    ``docs.example.com`` would either fail (NXDOMAIN) or be flaky depending
    on network availability. Literal IP addresses in test URLs bypass DNS
    entirely (parsed directly by ``ipaddress``), so negative SSRF tests
    using e.g. ``http://127.0.0.1/`` are unaffected by this stub and still
    exercise the real guard logic end-to-end.
    """

    def _fake_resolve_all(hostname: str) -> list:
        try:
            return [ipaddress.ip_address(hostname)]
        except ValueError:
            return [ipaddress.ip_address("93.184.216.34")]  # fixed public IP

    monkeypatch.setattr(
        "api.security.url_guard._resolve_all", _fake_resolve_all
    )


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


class TestHealthCheck:
    """Tests for GET /health."""

    @pytest.mark.asyncio
    async def test_health_returns_200(self, client: AsyncClient) -> None:
        response = await client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"


# ---------------------------------------------------------------------------
# Scrape endpoint (#15)
# ---------------------------------------------------------------------------


class TestScrapeEndpoint:
    """Tests for POST /api/v1/scrape."""

    @pytest.mark.asyncio
    async def test_create_scrape_job(self, client: AsyncClient) -> None:
        """Submitting a scrape request returns 202 with a job ID."""
        response = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com", "max_pages": 10},
        )
        assert response.status_code == 202
        body = response.json()
        assert body["data"]["job_id"].startswith("job_")
        assert body["data"]["status"] == "pending"
        assert body["meta"]["request_id"].startswith("req_")

    @pytest.mark.asyncio
    async def test_scrape_invalid_url(self, client: AsyncClient) -> None:
        """Invalid URL returns 422 validation error."""
        response = await client.post(
            "/api/v1/scrape",
            json={"url": "not-a-url"},
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_scrape_max_pages_validation(self, client: AsyncClient) -> None:
        """max_pages must be between 1 and 10000."""
        response = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com", "max_pages": 0},
        )
        assert response.status_code == 422

        response = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com", "max_pages": 99999},
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_scrape_requires_authentication(self, client: AsyncClient) -> None:
        """Fix 1: an unauthenticated request is rejected with 401."""
        response = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com"},
            headers={"Authorization": ""},
        )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_scrape_rejects_loopback_url(self, client: AsyncClient) -> None:
        """Fix 4a (SSRF): a loopback target is rejected with 400."""
        response = await client.post(
            "/api/v1/scrape",
            json={"url": "http://127.0.0.1:8000/admin"},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "UNSAFE_URL"

    @pytest.mark.asyncio
    async def test_scrape_rejects_cloud_metadata_url(
        self, client: AsyncClient
    ) -> None:
        """Fix 4a (SSRF): the cloud metadata link-local address is rejected."""
        response = await client.post(
            "/api/v1/scrape",
            json={"url": "http://169.254.169.254/latest/meta-data/"},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "UNSAFE_URL"

    @pytest.mark.asyncio
    async def test_scrape_rejects_private_webhook_url(
        self, client: AsyncClient
    ) -> None:
        """Fix 4a (SSRF): a private-network webhook_url is rejected too."""
        response = await client.post(
            "/api/v1/scrape",
            json={
                "url": "https://docs.example.com",
                "webhook_url": "http://10.0.0.5/internal-callback",
            },
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "UNSAFE_URL"

    @pytest.mark.asyncio
    async def test_scrape_accepts_default_markdown_output_format(
        self, client: AsyncClient
    ) -> None:
        """The only value the engine produces is still accepted (202)."""
        response = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com", "output_format": "markdown"},
        )
        assert response.status_code == 202

    @pytest.mark.asyncio
    async def test_scrape_rejects_unsupported_output_format(
        self, client: AsyncClient
    ) -> None:
        """output_format bug fix: the field previously accepted any string
        and silently ignored it -- ScraperService.start_scrape() never took
        the value, so the API promised a choice it never honored. A
        non-markdown value is now rejected outright with a clear 400
        instead of quietly always producing markdown."""
        response = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com", "output_format": "json"},
        )
        assert response.status_code == 400
        body = response.json()
        assert body["detail"]["code"] == "UNSUPPORTED_OUTPUT_FORMAT"
        assert "json" in body["detail"]["message"]
        assert "markdown" in body["detail"]["message"]


# ---------------------------------------------------------------------------
# Job status/result endpoints (#16, #17)
# ---------------------------------------------------------------------------


class TestJobEndpoints:
    """Tests for GET /api/v1/jobs endpoints."""

    @pytest.mark.asyncio
    async def test_get_job_status(self, client: AsyncClient) -> None:
        """Created job is retrievable by ID."""
        create_resp = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com"},
        )
        job_id = create_resp.json()["data"]["job_id"]

        response = await client.get(f"/api/v1/jobs/{job_id}")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["job_id"] == job_id
        assert data["status"] == "pending"

    @pytest.mark.asyncio
    async def test_get_job_not_found(self, client: AsyncClient) -> None:
        """Non-existent job returns 404."""
        response = await client.get("/api/v1/jobs/job_nonexistent")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_get_job_result_not_complete(self, client: AsyncClient) -> None:
        """Requesting result of pending job returns 409."""
        create_resp = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com"},
        )
        job_id = create_resp.json()["data"]["job_id"]

        response = await client.get(f"/api/v1/jobs/{job_id}/result")
        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_get_job_result_completed(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Completed job result is retrievable."""
        create_resp = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com"},
        )
        job_id = create_resp.json()["data"]["job_id"]

        # Manually complete the job via repository
        repo = JobRepository(db_session)
        await repo.update(
            job_id,
            status=JobStatus.COMPLETED.value,
            completed_at=datetime.now(timezone.utc),
            pages_scraped=5,
            output_files=["page1.md", "page2.md"],
            summary={"total": 5},
        )
        await db_session.commit()

        response = await client.get(f"/api/v1/jobs/{job_id}/result")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["total_pages"] == 5
        assert len(data["output_files"]) == 2

    @pytest.mark.asyncio
    async def test_get_job_result_failed_includes_error_message(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """A failed job's /result now surfaces WHY, matching what the
        sibling status endpoint already exposes -- previously this endpoint
        dropped error_message entirely."""
        create_resp = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com"},
        )
        job_id = create_resp.json()["data"]["job_id"]

        repo = JobRepository(db_session)
        await repo.update(
            job_id,
            status=JobStatus.FAILED.value,
            completed_at=datetime.now(timezone.utc),
            error_message="simulated scraper crash",
        )
        await db_session.commit()

        response = await client.get(f"/api/v1/jobs/{job_id}/result")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["status"] == "failed"
        assert data["error_message"] == "simulated scraper crash"

    @pytest.mark.asyncio
    async def test_get_job_result_cancelled_returns_200_not_409(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """CANCELLED terminal-status bug fix: cancelled is a terminal
        JobStatus value, so /result must not answer it with a permanent 409
        ("still cancelled") the way a genuinely in-flight job gets. The
        reason (when known) surfaces via error_message, the same field used
        for failed jobs; output_files/total_pages stay honestly empty since
        no code path in this codebase populates partial results for a
        cancelled job."""
        create_resp = await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com"},
        )
        job_id = create_resp.json()["data"]["job_id"]

        repo = JobRepository(db_session)
        await repo.update(
            job_id,
            status=JobStatus.CANCELLED.value,
            completed_at=datetime.now(timezone.utc),
            error_message="cancelled by user request",
        )
        await db_session.commit()

        response = await client.get(f"/api/v1/jobs/{job_id}/result")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["status"] == "cancelled"
        assert data["error_message"] == "cancelled by user request"
        assert data["output_files"] == []

    @pytest.mark.asyncio
    async def test_list_jobs(self, client: AsyncClient) -> None:
        """List endpoint returns all created jobs."""
        await client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com"},
        )
        await client.post(
            "/api/v1/scrape",
            json={"url": "https://other.example.com"},
        )

        response = await client.get("/api/v1/jobs")
        assert response.status_code == 200
        body = response.json()
        assert len(body["data"]) == 2
        assert body["meta"]["total"] == 2

    @pytest.mark.asyncio
    async def test_list_jobs_scoped_to_owner(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Fix 3: another caller's jobs never appear in this caller's list."""
        await client.post("/api/v1/scrape", json={"url": "https://docs.example.com"})

        other_user_repo = UserRepository(db_session)
        other_user = await other_user_repo.create(email=f"other-{uuid4().hex[:8]}@example.com")
        other_key_repo = APIKeyRepository(db_session)
        _, other_raw_key = await other_key_repo.create(other_user.user_id, "other")
        await db_session.commit()

        response = await client.get(
            "/api/v1/jobs",
            headers={"Authorization": f"Bearer {other_raw_key}"},
        )
        assert response.status_code == 200
        assert response.json()["data"] == []

    @pytest.mark.asyncio
    async def test_get_job_status_not_owned_returns_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Fix 3 (IDOR): fetching another caller's job returns 404, not the job."""
        create_resp = await client.post(
            "/api/v1/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        other_user_repo = UserRepository(db_session)
        other_user = await other_user_repo.create(email=f"other-{uuid4().hex[:8]}@example.com")
        other_key_repo = APIKeyRepository(db_session)
        _, other_raw_key = await other_key_repo.create(other_user.user_id, "other")
        await db_session.commit()

        response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers={"Authorization": f"Bearer {other_raw_key}"},
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_jobs_require_authentication(self, client: AsyncClient) -> None:
        """Fix 1: listing jobs without credentials is rejected with 401."""
        response = await client.get("/api/v1/jobs", headers={"Authorization": ""})
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Process endpoint (#18)
# ---------------------------------------------------------------------------


class TestProcessEndpoint:
    """Tests for POST /api/v1/process."""

    @pytest.mark.asyncio
    async def test_create_process_job(self, client: AsyncClient) -> None:
        """Submitting a process request with a sandbox-relative dir returns 202."""
        response = await client.post(
            "/api/v1/process",
            json={"input_dir": "some-scrape-job-output"},
        )
        assert response.status_code == 202
        body = response.json()
        assert body["data"]["job_id"].startswith("job_")
        assert body["data"]["status"] == "pending"

    @pytest.mark.asyncio
    async def test_process_rejects_path_traversal(self, client: AsyncClient) -> None:
        """Fix 4b: input_dir escaping the sandbox base is rejected with 400."""
        response = await client.post(
            "/api/v1/process",
            json={"input_dir": "/etc"},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "INVALID_INPUT_DIR"

    @pytest.mark.asyncio
    async def test_process_rejects_dotdot_traversal(
        self, client: AsyncClient
    ) -> None:
        """Fix 4b: a relative ``..`` escape is rejected with 400."""
        response = await client.post(
            "/api/v1/process",
            json={"input_dir": "../../etc"},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "INVALID_INPUT_DIR"

    @pytest.mark.asyncio
    async def test_process_requires_authentication(
        self, client: AsyncClient
    ) -> None:
        """Fix 1: an unauthenticated request is rejected with 401."""
        response = await client.post(
            "/api/v1/process",
            json={"input_dir": "some-scrape-job-output"},
            headers={"Authorization": ""},
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Auth endpoints (#20, #21)
# ---------------------------------------------------------------------------


class TestAuthEndpoints:
    """Tests for /api/v1/auth endpoints."""

    @pytest.mark.asyncio
    async def test_register_user(self, client: AsyncClient) -> None:
        """User registration returns 201 with user ID."""
        response = await client.post(
            "/api/v1/auth/register",
            json={"email": "test@example.com", "name": "Test User"},
        )
        assert response.status_code == 201
        data = response.json()["data"]
        assert data["user_id"].startswith("user_")
        assert data["email"] == "test@example.com"
        assert data["tier"] == "free"

    @pytest.mark.asyncio
    async def test_register_duplicate_email(self, client: AsyncClient) -> None:
        """Duplicate email returns 409."""
        await client.post(
            "/api/v1/auth/register",
            json={"email": "dupe@example.com"},
        )
        response = await client.post(
            "/api/v1/auth/register",
            json={"email": "dupe@example.com"},
        )
        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_create_and_list_api_keys(self, client: AsyncClient) -> None:
        """Fix 2: the new key is created for — and listed under — the
        authenticated caller's own account, never a client-supplied user_id
        (the ``POST /keys`` endpoint no longer accepts one at all)."""
        create_resp = await client.post(
            "/api/v1/auth/keys",
            json={"name": "Test Key"},
        )
        assert create_resp.status_code == 201
        key_data = create_resp.json()["data"]
        assert key_data["key"].startswith("pk_")
        assert key_data["name"] == "Test Key"

        list_resp = await client.get("/api/v1/auth/keys")
        assert list_resp.status_code == 200
        keys = list_resp.json()["data"]["keys"]
        # The pre-existing bootstrap key + the one just created.
        assert len(keys) == 2
        assert {k["key"] for k in keys} == {None}  # Full key never listed
        names = {k["name"] for k in keys}
        assert "Test Key" in names
        assert "bootstrap" in names

    @pytest.mark.asyncio
    async def test_create_api_key_requires_authentication(
        self, client: AsyncClient
    ) -> None:
        """Fix 1: creating a key without credentials is rejected with 401
        (this closes the account-takeover hole where any caller could mint
        a key for an arbitrary client-supplied user_id)."""
        response = await client.post(
            "/api/v1/auth/keys",
            json={"name": "Attacker Key"},
            headers={"Authorization": ""},
        )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_revoke_api_key(self, client: AsyncClient) -> None:
        """Revoked key is deactivated."""
        create_resp = await client.post(
            "/api/v1/auth/keys",
            json={"name": "Revoke Me"},
        )
        key_id = create_resp.json()["data"]["key_id"]

        del_resp = await client.delete(f"/api/v1/auth/keys/{key_id}")
        assert del_resp.status_code == 200

    @pytest.mark.asyncio
    async def test_revoke_api_key_not_owned_returns_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Fix 2/3: revoking a key owned by a different user returns 404."""
        other_user_repo = UserRepository(db_session)
        other_user = await other_user_repo.create(email=f"other-{uuid4().hex[:8]}@example.com")
        other_key_repo = APIKeyRepository(db_session)
        other_key, _ = await other_key_repo.create(other_user.user_id, "not-yours")
        await db_session.commit()

        response = await client.delete(f"/api/v1/auth/keys/{other_key.key_id}")
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# Billing endpoints (#26, #27)
# ---------------------------------------------------------------------------


class TestBillingEndpoints:
    """Tests for /api/v1/billing endpoints."""

    @pytest.mark.asyncio
    async def test_list_plans(self, client: AsyncClient) -> None:
        """Plans endpoint returns all three tiers."""
        response = await client.get("/api/v1/billing/plans")
        assert response.status_code == 200
        plans = response.json()["data"]
        assert len(plans) == 3
        tiers = {p["tier"] for p in plans}
        assert tiers == {"free", "pro", "enterprise"}

    @pytest.mark.asyncio
    async def test_checkout_free_tier_rejected(self, client: AsyncClient) -> None:
        """Cannot create checkout for free tier."""
        response = await client.post(
            "/api/v1/billing/checkout",
            json={
                "tier": "free",
                "success_url": "https://example.com/success",
                "cancel_url": "https://example.com/cancel",
            },
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_checkout_requires_authentication(
        self, client: AsyncClient
    ) -> None:
        """Fix 1: checkout without credentials is rejected with 401."""
        response = await client.post(
            "/api/v1/billing/checkout",
            json={
                "tier": "pro",
                "success_url": "https://example.com/success",
                "cancel_url": "https://example.com/cancel",
            },
            headers={"Authorization": ""},
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Usage endpoints (#29)
# ---------------------------------------------------------------------------


class TestUsageEndpoints:
    """Tests for /api/v1/usage endpoints."""

    @pytest.mark.asyncio
    async def test_get_usage_summary(self, client: AsyncClient) -> None:
        """Usage summary returns usage data."""
        response = await client.get("/api/v1/usage")
        assert response.status_code == 200
        data = response.json()["data"]
        assert "total_requests" in data
        assert "overage" in data

    @pytest.mark.asyncio
    async def test_get_daily_usage(self, client: AsyncClient) -> None:
        """Daily usage returns list of daily entries."""
        response = await client.get("/api/v1/usage/daily", params={"days": 7})
        assert response.status_code == 200
        data = response.json()["data"]
        assert isinstance(data, list)
        assert len(data) == 7

    @pytest.mark.asyncio
    async def test_usage_requires_authentication(self, client: AsyncClient) -> None:
        """Fix 1: usage summary without credentials is rejected with 401."""
        response = await client.get("/api/v1/usage", headers={"Authorization": ""})
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_usage_key_id_not_owned_returns_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Fix 2 (adjacent IDOR): querying another user's key_id is rejected."""
        other_user_repo = UserRepository(db_session)
        other_user = await other_user_repo.create(email=f"other-{uuid4().hex[:8]}@example.com")
        other_key_repo = APIKeyRepository(db_session)
        other_key, _ = await other_key_repo.create(other_user.user_id, "not-yours")
        await db_session.commit()

        response = await client.get(
            "/api/v1/usage", params={"key_id": other_key.key_id}
        )
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# Endpoints that must stay reachable WITHOUT authentication
# ---------------------------------------------------------------------------


class TestPublicEndpointsStayOpen:
    """Fix 1: confirms the explicitly-public surface stays public.

    Verified with ``Authorization: ""`` (no credentials at all) — anything
    other than 401 proves the endpoint truly doesn't require auth, not just
    that our bootstrap key happened to be valid.
    """

    @pytest.mark.asyncio
    async def test_register_reachable_without_auth(
        self, client: AsyncClient
    ) -> None:
        response = await client.post(
            "/api/v1/auth/register",
            json={"email": f"noauth-{uuid4().hex[:8]}@example.com"},
            headers={"Authorization": ""},
        )
        assert response.status_code == 201

    @pytest.mark.asyncio
    async def test_billing_plans_reachable_without_auth(
        self, client: AsyncClient
    ) -> None:
        response = await client.get(
            "/api/v1/billing/plans", headers={"Authorization": ""}
        )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_health_reachable_without_auth(self, client: AsyncClient) -> None:
        response = await client.get("/health", headers={"Authorization": ""})
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_webhooks_reachable_without_auth(
        self, client: AsyncClient
    ) -> None:
        """Stripe webhooks stay open (protected by signature, not API key)."""
        response = await client.post(
            "/api/v1/billing/webhooks",
            content=b'{"type": "checkout.session.completed"}',
            headers={"Authorization": "", "content-type": "application/json"},
        )
        # No valid Stripe signature was sent, so this is a 400 — the point of
        # this test is that it is NOT 401 (unauthenticated is not the reason
        # for the rejection).
        assert response.status_code == 400
        assert response.status_code != 401


# ---------------------------------------------------------------------------
# API key verification (repository integration, #20)
# ---------------------------------------------------------------------------


class TestAPIKeyAuth:
    """Tests for API key authentication via repository."""

    @pytest.mark.asyncio
    async def test_valid_api_key_verification(
        self, db_session: AsyncSession
    ) -> None:
        """APIKeyRepository correctly verifies a valid key."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("auth@example.com")
        await db_session.commit()

        key_repo = APIKeyRepository(db_session)
        key_data, raw_key = await key_repo.create(user.user_id, "test")
        await db_session.commit()

        verified = await key_repo.verify(raw_key)
        assert verified is not None
        assert verified.key_id == key_data.key_id

    @pytest.mark.asyncio
    async def test_invalid_api_key_rejected(
        self, db_session: AsyncSession
    ) -> None:
        """Invalid key returns None."""
        key_repo = APIKeyRepository(db_session)
        verified = await key_repo.verify("pk_invalid_key_12345")
        assert verified is None

    @pytest.mark.asyncio
    async def test_revoked_key_rejected(
        self, db_session: AsyncSession
    ) -> None:
        """Revoked key returns None on verification."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("revoked@example.com")
        await db_session.commit()

        key_repo = APIKeyRepository(db_session)
        key_data, raw_key = await key_repo.create(user.user_id, "revoke-test")
        await db_session.commit()

        await key_repo.revoke(key_data.key_id, user.user_id)
        await db_session.commit()

        verified = await key_repo.verify(raw_key)
        assert verified is None


# ---------------------------------------------------------------------------
# Usage service logic (#25, #30)
# ---------------------------------------------------------------------------


class TestUsageService:
    """Tests for usage tracking and overage detection (in-memory service)."""

    @pytest.mark.asyncio
    async def test_record_and_check_usage(self) -> None:
        """Usage is tracked and rate limits are enforced."""
        from api.models.schemas import BillingTier
        from api.services.usage import UsageService

        svc = UsageService()
        for _ in range(5):
            svc.record(
                endpoint="/api/v1/scrape",
                method="POST",
                status_code=202,
                response_time_ms=100.0,
                key_id="test_key",
            )

        allowed, remaining = svc.check_rate_limit("test_key", BillingTier.FREE)
        assert allowed is True
        assert remaining == 95  # 100 - 5

    @pytest.mark.asyncio
    async def test_overage_detection(self) -> None:
        """Overage is detected when usage exceeds soft limit."""
        from api.models.schemas import BillingTier
        from api.services.usage import UsageService

        svc = UsageService()
        for _ in range(125):
            svc.record(
                endpoint="/api/v1/scrape",
                method="POST",
                status_code=202,
                response_time_ms=50.0,
                key_id="heavy_user",
            )

        overage = svc.check_overage("heavy_user", BillingTier.FREE)
        assert overage["is_over_soft"] is True
        assert overage["is_over_hard"] is False
        assert overage["usage_percentage"] == 125.0
