"""Dashboard API integration tests.

Covers the Clerk-authenticated ``/api/v1/dashboard/*`` surface (ADR-008):
profile, API-key bootstrap, usage, jobs (incl. the two previously-missing
core workflows — starting a scrape job and downloading a result file), and
billing. Also covers the usage/key_id middleware fix (api/middleware/usage.py)
via a round-trip test against the pre-existing API-key-authenticated
``/api/v1/usage`` endpoint.

Auth mocking: Clerk JWT verification (RS256 against a live JWKS endpoint) is
out of scope for a unit/integration test per testing-quality.md ("never call
real external services"). Instead, ``get_dashboard_user`` is overridden via
FastAPI's ``dependency_overrides`` to return a pre-provisioned ``User``
directly — the standard FastAPI testing pattern, and the same mechanism
already used for ``get_db_session`` in tests/test_api.py. The 401 tests use a
SEPARATE client that does NOT override ``get_dashboard_user``, so they still
exercise the real "missing credentials" rejection path.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.app import create_app
from api.config import settings
from api.db.models import User
from api.db.repositories import APIKeyRepository, JobRepository, UserRepository
from api.db.session import get_db_session
from api.middleware.clerk_auth import get_dashboard_user
from api.models.schemas import BillingTier, JobStatus
from api.services.usage import TIER_LIMITS


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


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
async def other_dashboard_user(db_session: AsyncSession) -> User:
    """A second, unrelated dashboard user — used for cross-owner 404 checks."""
    user_repo = UserRepository(db_session)
    user = await user_repo.get_or_create_by_clerk_id(
        clerk_user_id=f"clerk_{uuid4().hex[:10]}",
        email=f"other-dash-{uuid4().hex[:10]}@example.com",
        email_is_verified=True,
    )
    await db_session.commit()
    return user


@pytest_asyncio.fixture
async def client(app_with_db, dashboard_user: User):
    """Async client pre-authenticated as ``dashboard_user`` via dependency override."""

    async def override_dashboard_user() -> User:
        return dashboard_user

    app_with_db.dependency_overrides[get_dashboard_user] = override_dashboard_user
    transport = ASGITransport(app=app_with_db)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture
async def anon_client(app_with_db):
    """Async client with NO auth override — exercises the real 401 path."""
    transport = ASGITransport(app=app_with_db)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@dataclass
class BootstrapKey:
    """A user + API key provisioned directly via the repositories for tests."""

    user_id: str
    key_id: str
    raw_key: str


@pytest_asyncio.fixture
async def bootstrap_key(db_session: AsyncSession) -> BootstrapKey:
    """Provision a user and an active API key, bypassing the HTTP layer."""
    user_repo = UserRepository(db_session)
    user = await user_repo.create(email=f"bootstrap-{uuid4().hex[:10]}@example.com")
    key_repo = APIKeyRepository(db_session)
    api_key, raw_key = await key_repo.create(user_id=user.user_id, name="bootstrap")
    await db_session.commit()
    return BootstrapKey(user_id=user.user_id, key_id=api_key.key_id, raw_key=raw_key)


@pytest_asyncio.fixture
async def api_key_client(app_with_db, bootstrap_key: BootstrapKey):
    """Async client authenticated with a real (bearer) API key, not Clerk."""
    transport = ASGITransport(app=app_with_db)
    headers = {"Authorization": f"Bearer {bootstrap_key.raw_key}"}
    async with AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as ac:
        yield ac


@pytest.fixture(autouse=True)
def _mock_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the SSRF guard's DNS resolution so tests never hit the network."""

    def _fake_resolve_all(hostname: str) -> list:
        try:
            return [ipaddress.ip_address(hostname)]
        except ValueError:
            return [ipaddress.ip_address("93.184.216.34")]  # fixed public IP

    monkeypatch.setattr("api.security.url_guard._resolve_all", _fake_resolve_all)


# ---------------------------------------------------------------------------
# Profile (Task 1 contract: GET /dashboard/me)
# ---------------------------------------------------------------------------


class TestDashboardProfile:
    @pytest.mark.asyncio
    async def test_get_me_returns_profile(
        self, client: AsyncClient, dashboard_user: User
    ) -> None:
        response = await client.get("/api/v1/dashboard/me")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["user_id"] == dashboard_user.user_id
        assert data["email"] == dashboard_user.email
        assert data["tier"] == "free"
        assert data["clerk_user_id"] == dashboard_user.clerk_user_id

    @pytest.mark.asyncio
    async def test_get_me_requires_authentication(
        self, anon_client: AsyncClient
    ) -> None:
        response = await anon_client.get("/api/v1/dashboard/me")
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# API keys (Task 3: bootstrap gap)
# ---------------------------------------------------------------------------


class TestDashboardKeys:
    @pytest.mark.asyncio
    async def test_create_first_key_returns_raw_key_once(
        self, client: AsyncClient
    ) -> None:
        """A brand-new dashboard user (zero keys) can mint their first key."""
        response = await client.post(
            "/api/v1/dashboard/keys", json={"name": "My First Key"}
        )
        assert response.status_code == 201
        data = response.json()["data"]
        assert data["raw_key"].startswith("pk_")
        assert data["key"]["name"] == "My First Key"
        assert data["key"]["prefix"] == data["raw_key"][:12]
        # The nested key object never carries the raw key itself.
        assert "key" not in data["key"] or "raw_key" not in data["key"]

    @pytest.mark.asyncio
    async def test_list_keys_scoped_to_caller(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        other_dashboard_user: User,
    ) -> None:
        await client.post("/api/v1/dashboard/keys", json={"name": "Mine"})

        other_key_repo = APIKeyRepository(db_session)
        await other_key_repo.create(other_dashboard_user.user_id, "not-mine")
        await db_session.commit()

        response = await client.get("/api/v1/dashboard/keys")
        assert response.status_code == 200
        keys = response.json()["data"]
        assert isinstance(keys, list)
        assert len(keys) == 1
        assert keys[0]["name"] == "Mine"

    @pytest.mark.asyncio
    async def test_revoke_own_key(self, client: AsyncClient) -> None:
        create_resp = await client.post(
            "/api/v1/dashboard/keys", json={"name": "Revoke Me"}
        )
        key_id = create_resp.json()["data"]["key"]["key_id"]

        response = await client.delete(f"/api/v1/dashboard/keys/{key_id}")
        assert response.status_code == 200
        assert response.json()["data"]["status"] == "revoked"

    @pytest.mark.asyncio
    async def test_revoke_foreign_key_returns_404(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        other_dashboard_user: User,
    ) -> None:
        other_key_repo = APIKeyRepository(db_session)
        other_key, _ = await other_key_repo.create(
            other_dashboard_user.user_id, "not-yours"
        )
        await db_session.commit()

        response = await client.delete(f"/api/v1/dashboard/keys/{other_key.key_id}")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_create_key_requires_authentication(
        self, anon_client: AsyncClient
    ) -> None:
        response = await anon_client.post(
            "/api/v1/dashboard/keys", json={"name": "Attacker Key"}
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------


class TestDashboardUsage:
    @pytest.mark.asyncio
    async def test_usage_summary_zero_state_before_any_key(
        self, client: AsyncClient
    ) -> None:
        """A user with no API key yet sees an honest all-zero summary."""
        response = await client.get("/api/v1/dashboard/usage")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["total_requests"] == 0
        assert data["total_pages"] == 0
        assert data["total_errors"] == 0
        assert data["rate_limit"]["used"] == 0

    @pytest.mark.asyncio
    async def test_daily_usage_returns_requested_day_count(
        self, client: AsyncClient
    ) -> None:
        response = await client.get(
            "/api/v1/dashboard/usage/daily", params={"days": 5}
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert len(data) == 5
        assert all({"date", "request_count", "pages_scraped", "errors"} <= e.keys() for e in data)

    @pytest.mark.asyncio
    async def test_usage_requires_authentication(
        self, anon_client: AsyncClient
    ) -> None:
        response = await anon_client.get("/api/v1/dashboard/usage")
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_usage_reflects_activity_on_dashboard_issued_key(
        self, client: AsyncClient, app_with_db
    ) -> None:
        """A key minted via POST /dashboard/keys is used to call the scrape
        API, and the resulting usage is visible back through
        GET /dashboard/usage — ties Task 3 (key bootstrap) and Task 4
        (usage/key_id fix) together end-to-end.

        Expected count is 2, not 1: enforcement (api/middleware/rate_limit.py)
        has always charged BOTH the ``POST /dashboard/keys`` call itself
        (Clerk-authenticated, billed against ``user.user_id`` via
        ``enforce_dashboard_rate_limit``) and the subsequent API-key-borne
        ``POST /api/v1/scrape`` call to the SAME shared per-user bucket.
        Before the dashboard usage read-path fix, the display disagreed with
        this by summing only per-key buckets — so it silently dropped the
        key-creation call's own contribution and showed 1. Reading the
        actual enforced ``user.user_id`` bucket now shows the true count.
        """
        create_resp = await client.post(
            "/api/v1/dashboard/keys", json={"name": "Usage Probe"}
        )
        raw_key = create_resp.json()["data"]["raw_key"]

        transport = ASGITransport(app=app_with_db)
        headers = {"Authorization": f"Bearer {raw_key}"}
        async with AsyncClient(
            transport=transport, base_url="http://test", headers=headers
        ) as ac:
            scrape_resp = await ac.post(
                "/api/v1/scrape", json={"url": "https://docs.example.com"}
            )
            assert scrape_resp.status_code == 202

        response = await client.get("/api/v1/dashboard/usage")
        assert response.status_code == 200
        assert response.json()["data"]["total_requests"] == 2

    @pytest.mark.asyncio
    async def test_usage_reflects_activity_with_no_api_key_at_all(
        self, client: AsyncClient
    ) -> None:
        """Enforcement/display-parity regression (2026-07 fix).

        Rate-limit ENFORCEMENT is keyed on ``User.user_id``
        (api/middleware/rate_limit.py) — shared between the dashboard and
        every API key a user owns (ADR-008). This user never creates an API
        key at all: every request goes through Clerk auth only. Before the
        fix, GET /dashboard/usage aggregated per ACTIVE API KEY, so a
        keyless dashboard user always saw an all-zero summary — they could
        run straight into a 429 while the dashboard insisted they had used
        nothing. This proves the displayed usage now agrees with what is
        actually enforced.
        """
        scrape_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        assert scrape_resp.status_code == 202

        # usage/daily must also reflect the keyless activity (not a
        # zero-filled placeholder) — read before the daily-usage GET
        # itself is recorded, so it reflects exactly the one prior request.
        daily_resp = await client.get(
            "/api/v1/dashboard/usage/daily", params={"days": 1}
        )
        assert daily_resp.status_code == 200
        [today] = daily_resp.json()["data"]
        assert today["request_count"] == 1

        # The summary GET below is itself a tracked dashboard request, so
        # by the time it runs, both prior requests (scrape + daily-usage
        # GET) have been recorded.
        summary_resp = await client.get("/api/v1/dashboard/usage")
        assert summary_resp.status_code == 200
        summary = summary_resp.json()["data"]
        expected_limit = TIER_LIMITS[BillingTier.FREE]["requests_per_hour"]
        assert summary["total_requests"] == 2
        assert summary["rate_limit"]["used"] == 2
        # The limit is the single per-user bucket actually enforced — NOT
        # scaled by an active-key count (this user has zero keys).
        assert summary["rate_limit"]["limit"] == expected_limit
        assert summary["rate_limit"]["remaining"] == expected_limit - 2


# ---------------------------------------------------------------------------
# Jobs — including the two previously-missing core workflows
# ---------------------------------------------------------------------------


class TestDashboardScrapeJob:
    @pytest.mark.asyncio
    async def test_create_scrape_job(self, client: AsyncClient) -> None:
        response = await client.post(
            "/api/v1/dashboard/scrape",
            json={"url": "https://docs.example.com", "max_pages": 10},
        )
        assert response.status_code == 202
        data = response.json()["data"]
        assert data["job_id"].startswith("job_")
        assert data["status"] == "pending"

    @pytest.mark.asyncio
    async def test_create_scrape_job_rejects_ssrf_target(
        self, client: AsyncClient
    ) -> None:
        response = await client.post(
            "/api/v1/dashboard/scrape",
            json={"url": "http://127.0.0.1:8000/admin"},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "UNSAFE_URL"

    @pytest.mark.asyncio
    async def test_create_scrape_job_requires_authentication(
        self, anon_client: AsyncClient
    ) -> None:
        response = await anon_client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_create_scrape_job_rejects_unsupported_output_format(
        self, client: AsyncClient
    ) -> None:
        """output_format bug fix (dashboard surface): same rejection as the
        API-key surface -- the field previously accepted any string and
        silently produced markdown regardless."""
        response = await client.post(
            "/api/v1/dashboard/scrape",
            json={"url": "https://docs.example.com", "output_format": "pdf"},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "UNSUPPORTED_OUTPUT_FORMAT"


class TestDashboardJobsList:
    @pytest.mark.asyncio
    async def test_created_job_appears_in_list(self, client: AsyncClient) -> None:
        await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )

        response = await client.get("/api/v1/dashboard/jobs")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["total"] == 1
        assert len(data["jobs"]) == 1
        assert data["page"] == 1

    @pytest.mark.asyncio
    async def test_list_scoped_to_owner(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        other_dashboard_user: User,
    ) -> None:
        await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )

        job_repo = JobRepository(db_session)
        await job_repo.create(
            url="https://other.example.com", owner_user_id=other_dashboard_user.user_id
        )
        await db_session.commit()

        response = await client.get("/api/v1/dashboard/jobs")
        assert response.json()["data"]["total"] == 1

    @pytest.mark.asyncio
    async def test_list_includes_jobs_submitted_via_owned_api_key(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        dashboard_user: User,
    ) -> None:
        """Jobs submitted via any of the user's API keys also show up in
        the unified dashboard view (ADR-008: same underlying User)."""
        key_repo = APIKeyRepository(db_session)
        api_key, _ = await key_repo.create(dashboard_user.user_id, "cli-key")
        job_repo = JobRepository(db_session)
        await job_repo.create(url="https://via-key.example.com", owner_key_id=api_key.key_id)
        await db_session.commit()

        response = await client.get("/api/v1/dashboard/jobs")
        assert response.json()["data"]["total"] == 1

    @pytest.mark.asyncio
    async def test_jobs_require_authentication(self, anon_client: AsyncClient) -> None:
        response = await anon_client.get("/api/v1/dashboard/jobs")
        assert response.status_code == 401


class TestDashboardJobDetailAndResult:
    @pytest.mark.asyncio
    async def test_get_job_returns_full_shape(self, client: AsyncClient) -> None:
        create_resp = await client.post(
            "/api/v1/dashboard/scrape",
            json={"url": "https://docs.example.com", "max_pages": 25},
        )
        job_id = create_resp.json()["data"]["job_id"]

        response = await client.get(f"/api/v1/dashboard/jobs/{job_id}")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["job_id"] == job_id
        assert data["url"] == "https://docs.example.com/"
        assert data["max_pages"] == 25
        assert data["status"] == "pending"

    @pytest.mark.asyncio
    async def test_get_foreign_job_returns_404(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        other_dashboard_user: User,
    ) -> None:
        job_repo = JobRepository(db_session)
        foreign_job = await job_repo.create(
            url="https://other.example.com", owner_user_id=other_dashboard_user.user_id
        )
        await db_session.commit()

        response = await client.get(f"/api/v1/dashboard/jobs/{foreign_job.job_id}")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_get_job_requires_authentication(
        self, anon_client: AsyncClient
    ) -> None:
        response = await anon_client.get("/api/v1/dashboard/jobs/job_whatever")
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_result_not_complete_returns_409(self, client: AsyncClient) -> None:
        create_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        response = await client.get(f"/api/v1/dashboard/jobs/{job_id}/result")
        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_result_completed_returns_data(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        create_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        job_repo = JobRepository(db_session)
        await job_repo.update(
            job_id,
            status=JobStatus.COMPLETED.value,
            pages_scraped=3,
            output_files=["https://docs.example.com/a"],
            summary={"total": 3},
        )
        await db_session.commit()

        response = await client.get(f"/api/v1/dashboard/jobs/{job_id}/result")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["total_pages"] == 3

    @pytest.mark.asyncio
    async def test_result_failed_includes_error_message(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """A failed job's /result now surfaces WHY (dashboard surface)."""
        create_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        job_repo = JobRepository(db_session)
        await job_repo.update(
            job_id,
            status=JobStatus.FAILED.value,
            error_message="simulated scraper crash",
        )
        await db_session.commit()

        response = await client.get(f"/api/v1/dashboard/jobs/{job_id}/result")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["status"] == "failed"
        assert data["error_message"] == "simulated scraper crash"

    @pytest.mark.asyncio
    async def test_result_cancelled_returns_200_not_409(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """CANCELLED terminal-status bug fix (dashboard surface): a
        cancelled job's /result no longer answers with a permanent 409.
        The dashboard UI (job-result-dialog.tsx) still disables the result
        action for 'cancelled' in the jobs table -- that dialog never opens
        for a cancelled row, so this backend-only fix cannot regress it --
        but the endpoint itself is now honest for direct API callers."""
        create_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        job_repo = JobRepository(db_session)
        await job_repo.update(
            job_id,
            status=JobStatus.CANCELLED.value,
            error_message="cancelled by user request",
        )
        await db_session.commit()

        response = await client.get(f"/api/v1/dashboard/jobs/{job_id}/result")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["status"] == "cancelled"
        assert data["error_message"] == "cancelled by user request"
        assert data["output_files"] == []

    @pytest.mark.asyncio
    async def test_result_foreign_job_returns_404(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        other_dashboard_user: User,
    ) -> None:
        job_repo = JobRepository(db_session)
        foreign_job = await job_repo.create(
            url="https://other.example.com", owner_user_id=other_dashboard_user.user_id
        )
        await db_session.commit()

        response = await client.get(
            f"/api/v1/dashboard/jobs/{foreign_job.job_id}/result"
        )
        assert response.status_code == 404


class TestDashboardJobDownload:
    @pytest.mark.asyncio
    async def test_download_returns_file_contents(
        self, client: AsyncClient, db_session: AsyncSession, tmp_path: Path
    ) -> None:
        output_dir = tmp_path / "job-output"
        output_dir.mkdir()
        result_file = output_dir / "result.md"
        result_file.write_text("# Scraped content\n")

        create_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        job_repo = JobRepository(db_session)
        await job_repo.update(
            job_id,
            status=JobStatus.COMPLETED.value,
            summary={"output_dir": str(output_dir)},
        )
        await db_session.commit()

        response = await client.get(
            f"/api/v1/dashboard/jobs/{job_id}/download", params={"file": "result.md"}
        )
        assert response.status_code == 200
        assert response.content == b"# Scraped content\n"

    @pytest.mark.asyncio
    async def test_download_rejects_path_traversal(
        self, client: AsyncClient, db_session: AsyncSession, tmp_path: Path
    ) -> None:
        output_dir = tmp_path / "job-output-2"
        output_dir.mkdir()

        create_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        job_repo = JobRepository(db_session)
        await job_repo.update(
            job_id,
            status=JobStatus.COMPLETED.value,
            summary={"output_dir": str(output_dir)},
        )
        await db_session.commit()

        response = await client.get(
            f"/api/v1/dashboard/jobs/{job_id}/download",
            params={"file": "../../../../../../etc/passwd"},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "INVALID_FILE_PATH"

    @pytest.mark.asyncio
    async def test_download_missing_file_returns_404(
        self, client: AsyncClient, db_session: AsyncSession, tmp_path: Path
    ) -> None:
        output_dir = tmp_path / "job-output-3"
        output_dir.mkdir()

        create_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        job_repo = JobRepository(db_session)
        await job_repo.update(
            job_id,
            status=JobStatus.COMPLETED.value,
            summary={"output_dir": str(output_dir)},
        )
        await db_session.commit()

        response = await client.get(
            f"/api/v1/dashboard/jobs/{job_id}/download",
            params={"file": "does-not-exist.md"},
        )
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "RESULT_FILE_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_download_not_complete_returns_409(
        self, client: AsyncClient
    ) -> None:
        create_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        response = await client.get(
            f"/api/v1/dashboard/jobs/{job_id}/download", params={"file": "result.md"}
        )
        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_download_cancelled_job_still_returns_409(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Deliberate scope decision (Task 3): unlike /result, /download
        keeps requiring COMPLETED. No code path in this codebase populates
        real output files for a cancelled job, so opening this endpoint for
        'cancelled' would promise partial results that don't exist."""
        create_resp = await client.post(
            "/api/v1/dashboard/scrape", json={"url": "https://docs.example.com"}
        )
        job_id = create_resp.json()["data"]["job_id"]

        job_repo = JobRepository(db_session)
        await job_repo.update(job_id, status=JobStatus.CANCELLED.value)
        await db_session.commit()

        response = await client.get(
            f"/api/v1/dashboard/jobs/{job_id}/download", params={"file": "result.md"}
        )
        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_download_foreign_job_returns_404(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        other_dashboard_user: User,
    ) -> None:
        job_repo = JobRepository(db_session)
        foreign_job = await job_repo.create(
            url="https://other.example.com", owner_user_id=other_dashboard_user.user_id
        )
        await job_repo.update(
            foreign_job.job_id,
            status=JobStatus.COMPLETED.value,
            summary={"output_dir": "/tmp/whatever"},
        )
        await db_session.commit()

        response = await client.get(
            f"/api/v1/dashboard/jobs/{foreign_job.job_id}/download",
            params={"file": "result.md"},
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_download_requires_authentication(
        self, anon_client: AsyncClient
    ) -> None:
        response = await anon_client.get(
            "/api/v1/dashboard/jobs/job_whatever/download", params={"file": "x.md"}
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Billing
# ---------------------------------------------------------------------------


class TestDashboardBilling:
    @pytest.mark.asyncio
    async def test_get_subscription(
        self, client: AsyncClient, dashboard_user: User
    ) -> None:
        response = await client.get("/api/v1/dashboard/subscription")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["tier"] == "free"
        assert data["status"] in ("active", "inactive")
        assert data["stripe_customer_id"] == dashboard_user.stripe_customer_id

    @pytest.mark.asyncio
    async def test_subscription_requires_authentication(
        self, anon_client: AsyncClient
    ) -> None:
        response = await anon_client.get("/api/v1/dashboard/subscription")
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_checkout_unknown_price_id_returns_400(
        self, client: AsyncClient
    ) -> None:
        response = await client.post(
            "/api/v1/dashboard/billing/checkout",
            json={"price_id": "price_does_not_exist"},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "INVALID_PRICE_ID"

    @pytest.mark.asyncio
    async def test_checkout_known_price_id_but_stripe_unconfigured_returns_400(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Proves price_id -> tier resolution succeeded (distinct error code
        from the unknown-price_id case) without ever calling real Stripe."""
        monkeypatch.setattr(settings, "stripe_price_pro", "price_pro_test")
        response = await client.post(
            "/api/v1/dashboard/billing/checkout",
            json={"price_id": "price_pro_test"},
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "CHECKOUT_ERROR"

    @pytest.mark.asyncio
    async def test_checkout_requires_authentication(
        self, anon_client: AsyncClient
    ) -> None:
        response = await anon_client.post(
            "/api/v1/dashboard/billing/checkout", json={"price_id": "price_pro_test"}
        )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_portal_without_stripe_configured_returns_400(
        self, client: AsyncClient
    ) -> None:
        response = await client.post("/api/v1/dashboard/billing/portal")
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "PORTAL_ERROR"

    @pytest.mark.asyncio
    async def test_portal_without_customer_returns_400(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With Stripe 'configured' but the user never checked out, the
        billing service must reject before ever calling the Stripe API."""
        monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
        response = await client.post("/api/v1/dashboard/billing/portal")
        assert response.status_code == 400
        assert "No billing account" in response.json()["detail"]["message"]

    @pytest.mark.asyncio
    async def test_portal_requires_authentication(
        self, anon_client: AsyncClient
    ) -> None:
        response = await anon_client.post("/api/v1/dashboard/billing/portal")
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Task 4 — usage/key_id middleware fix, proven via round-trip
# ---------------------------------------------------------------------------


class TestUsageKeyIdRoundTrip:
    @pytest.mark.asyncio
    async def test_recorded_usage_is_retrievable_under_same_verified_key(
        self, api_key_client: AsyncClient
    ) -> None:
        """Before the fix, the middleware recorded usage under a slice of
        the raw bearer token while the usage router read by the verified
        APIKey.key_id — two different strings that could never match, so
        usage summaries were always empty. This proves they now agree."""
        create_resp = await api_key_client.post(
            "/api/v1/scrape", json={"url": "https://docs.example.com"}
        )
        assert create_resp.status_code == 202

        usage_resp = await api_key_client.get("/api/v1/usage")
        assert usage_resp.status_code == 200
        assert usage_resp.json()["data"]["total_requests"] == 1

    @pytest.mark.asyncio
    async def test_unauthenticated_requests_are_not_recorded(
        self, api_key_client: AsyncClient
    ) -> None:
        """A request bearing an invalid-but-Bearer-shaped token must not be
        attributed to anyone's usage. Pre-fix, this is exactly the
        vulnerability described in the ticket: the middleware derived
        key_id from a slice of the RAW token (``auth_header[7:][:16]``)
        rather than the verified key, so an attacker who merely knew
        another key's public *prefix* could inflate that key's usage
        bucket with garbage/failed requests. Note: each GET /usage call
        below is itself an authenticated, tracked request, so it records
        itself immediately after computing its own response — the "before"
        read's self-recording is the only expected delta.
        """
        before = await api_key_client.get("/api/v1/usage")
        before_count = before.json()["data"]["total_requests"]

        unauth_resp = await api_key_client.post(
            "/api/v1/scrape",
            json={"url": "https://docs.example.com"},
            headers={"Authorization": "Bearer invalid_garbage_token_not_a_real_key"},
        )
        assert unauth_resp.status_code == 401

        after = await api_key_client.get("/api/v1/usage")
        # +1 accounts solely for the "before" GET recording itself after
        # returning its response — NOT for the rejected request above.
        assert after.json()["data"]["total_requests"] == before_count + 1
