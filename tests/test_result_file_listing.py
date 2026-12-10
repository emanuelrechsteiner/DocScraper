"""Integration tests proving the scrape-job ``output_files`` listing matches
what is actually downloadable (Task 1 bug fix).

Bug: ``api/workers/scrape_worker.py`` previously wrote
``output_files=list(result["visited_urls"])`` -- the CRAWLED URLS, not the
filenames ``docscraper.utils.scraper_helpers.clean_filename``/``save_content``
actually wrote to disk. Every dashboard "download result" click was
therefore a guaranteed ``404 RESULT_FILE_NOT_FOUND``, because the composed
path never existed. The fix
(``api.workers.scrape_worker._list_output_files``) replaces the derivation
with a real directory scan of the job's output directory.

This file proves the fix the way the original bug was missed: by running a
job all the way to completion (only the network/Playwright-touching
``ScraperService.start_scrape`` is mocked, so real files land under
``tmp_path``) and then calling the ACTUAL download endpoint for every
entry the job reports -- not just asserting on the DB row, which is exactly
the gap that let the original bug ship untested.
"""

from __future__ import annotations

import ipaddress
import json as _json
import logging
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects import sqlite as _sqlite_dialect
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from api.app import create_app
from api.db.models import Base, User
from api.db.repositories import UserRepository
from api.db.session import get_db_session
from api.middleware.clerk_auth import get_dashboard_user
from api.services.scraper_service import ScraperService
from api.workers.scrape_worker import run_scrape_job

# SQLite has no native JSONB type; teach it to store JSONB columns as TEXT,
# mirroring the identical registration in tests/conftest.py and
# tests/test_usage_tracking.py (idempotent -- only registers once).
if not hasattr(_sqlite_dialect.base.SQLiteTypeCompiler, "visit_JSONB"):
    _sqlite_dialect.base.SQLiteTypeCompiler.visit_JSONB = (  # type: ignore[attr-defined]
        lambda self, type_, **kw: "TEXT"
    )


# ---------------------------------------------------------------------------
# Fixtures — a single shared in-memory DB for both the HTTP client and the
# directly-invoked worker (StaticPool keeps every connection on the same
# underlying database; ``run_scrape_job`` creates its own session via the
# module-level ``async_session_factory()`` rather than an injected one, so
# it must be pointed at the same engine the HTTP client's dependency
# override uses — see the identical rationale in
# tests/test_usage_tracking.py::worker_db).
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def shared_engine():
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
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
def maker(shared_engine):
    return async_sessionmaker(shared_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def db_session(maker) -> AsyncSession:
    async with maker() as session:
        yield session
        await session.close()


@pytest_asyncio.fixture
async def dashboard_user(db_session: AsyncSession) -> User:
    user_repo = UserRepository(db_session)
    user = await user_repo.get_or_create_by_clerk_id(
        clerk_user_id=f"clerk_{uuid4().hex[:10]}",
        email=f"dash-{uuid4().hex[:10]}@example.com",
        email_is_verified=True,
    )
    await db_session.commit()
    return user


@pytest_asyncio.fixture
async def client(
    maker, dashboard_user: User, monkeypatch: pytest.MonkeyPatch
) -> AsyncClient:
    """Dashboard-authenticated HTTP client wired to ``maker``, with the
    worker's ``async_session_factory()`` pointed at the SAME database."""
    monkeypatch.setattr(
        "api.workers.scrape_worker.async_session_factory", lambda: maker
    )

    application = create_app()

    async def override_get_db():
        # Mirror api.db.session.get_db_session's commit-on-success behavior
        # (the real dependency this replaces) -- without it, writes made by
        # a request handler (e.g. job creation) are never visible to the
        # worker's own, separately-opened session.
        async with maker() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def override_dashboard_user() -> User:
        return dashboard_user

    application.dependency_overrides[get_db_session] = override_get_db
    application.dependency_overrides[get_dashboard_user] = override_dashboard_user

    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.fixture(autouse=True)
def _mock_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the SSRF guard's DNS resolution (both submission-time and the
    worker's re-validation before scraping) so tests never touch the
    network -- identical stub to test_api.py/test_dashboard_api.py."""

    def _fake_resolve_all(hostname: str) -> list:
        try:
            return [ipaddress.ip_address(hostname)]
        except ValueError:
            return [ipaddress.ip_address("93.184.216.34")]

    monkeypatch.setattr("api.security.url_guard._resolve_all", _fake_resolve_all)


def _fake_start_scrape_writing_real_files(files: dict[str, str], pages_failed: int = 0):
    """Build a fake ``ScraperService.start_scrape`` that writes real files to
    disk under the real ``output_dir`` layout and returns the real method's
    dict shape -- so ``run_scrape_job``'s directory-scan logic
    (``_list_output_files``) runs completely unmodified against real files.
    Only the network/Playwright-touching crawl itself is faked.

    Args:
        files: Mapping of relative-path-under-output-dir -> file content. A
            nested key (e.g. ``"en/guide.md"``) proves the scan handles
            subdirectories, even though today's scraper never creates them
            (``clean_filename`` replaces ``/`` with ``_``) -- see
            ``_list_output_files``'s docstring for why recursive scanning
            is still the right default.
        pages_failed: Value to report as ``pages_failed``.
    """

    async def _fake(
        self: ScraperService,
        url: str,
        max_pages: int = 100,
        job_id: str | None = None,
    ) -> dict[str, object]:
        output_dir = self.output_base_dir / (job_id or "default")
        output_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in files.items():
            target = output_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)

        return {
            "pages_scraped": len(files),
            "pages_failed": pages_failed,
            "output_dir": str(output_dir),
            "visited_urls": [f"{url}page-{i}" for i in range(len(files))],
            "failed_urls": [f"{url}bad-{i}" for i in range(pages_failed)],
        }

    return _fake


class TestScrapeOutputFilesMatchDownloadableFiles:
    """Regression coverage for the output_files/download 404 bug."""

    @pytest.mark.asyncio
    async def test_every_listed_output_file_is_downloadable(
        self,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """The real proof: run a job to completion, then hit the download
        endpoint for every entry the job reports -- not merely assert on
        the DB row, which is exactly the gap that let the bug ship."""
        monkeypatch.chdir(tmp_path)  # keeps ScraperService()'s default
        # output_base_dir ("scrape_output") inside tmp_path

        create_resp = await client.post(
            "/api/v1/dashboard/scrape",
            json={"url": "https://docs.example.com", "max_pages": 5},
        )
        assert create_resp.status_code == 202
        job_id = create_resp.json()["data"]["job_id"]

        real_files = {
            "getting-started.md": "# Getting Started\n",
            "guide_reference_a-very-long-url-path-segment_deadbeef.md": (
                "# Deep page (long-URL-derived filename)\n"
            ),
            "en/nested-guide.md": "# Nested (subdirectory)\n",
        }
        monkeypatch.setattr(
            ScraperService,
            "start_scrape",
            _fake_start_scrape_writing_real_files(real_files),
        )

        result = await run_scrape_job(ctx={}, job_id=job_id)
        assert result["pages_scraped"] == 3
        # visited_urls (the crawled URLs) must remain intact in the
        # summary -- the fix must not have thrown that data away, only
        # stopped using it to compute output_files.
        assert len(result["visited_urls"]) == 3

        result_resp = await client.get(f"/api/v1/dashboard/jobs/{job_id}/result")
        assert result_resp.status_code == 200
        data = result_resp.json()["data"]

        listed_files = data["output_files"]
        assert sorted(listed_files) == sorted(real_files)
        # Regression guard for the original bug shape: output_files must
        # never contain raw URLs (what the old, broken code stored).
        assert not any(f.startswith("http") for f in listed_files)

        # The actual proof: every listed entry must be retrievable through
        # the download endpoint, byte-for-byte.
        for rel_path in listed_files:
            download_resp = await client.get(
                f"/api/v1/dashboard/jobs/{job_id}/download",
                params={"file": rel_path},
            )
            assert download_resp.status_code == 200, (
                f"{rel_path!r} was listed in output_files but not "
                f"downloadable: {download_resp.status_code} "
                f"{download_resp.text}"
            )
            assert download_resp.content == real_files[rel_path].encode()

    @pytest.mark.asyncio
    async def test_missing_output_directory_yields_empty_list_not_crash(
        self,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A fully mocked start_scrape reporting an output_dir that was
        never created must not crash the worker: the job still completes,
        with an honestly empty output_files list (never invented), and the
        gap is logged rather than silenced."""
        monkeypatch.chdir(tmp_path)

        create_resp = await client.post(
            "/api/v1/dashboard/scrape",
            json={"url": "https://docs.example.com"},
        )
        job_id = create_resp.json()["data"]["job_id"]

        async def _fake_no_files(
            self: ScraperService,
            url: str,
            max_pages: int = 100,
            job_id: str | None = None,
        ) -> dict[str, object]:
            return {
                "pages_scraped": 0,
                "pages_failed": 0,
                "output_dir": str(tmp_path / "never-created"),
                "visited_urls": [],
                "failed_urls": [],
            }

        monkeypatch.setattr(ScraperService, "start_scrape", _fake_no_files)

        with caplog.at_level(logging.WARNING):
            result = await run_scrape_job(ctx={}, job_id=job_id)

        assert "error" not in result

        result_resp = await client.get(f"/api/v1/dashboard/jobs/{job_id}/result")
        assert result_resp.status_code == 200
        assert result_resp.json()["data"]["output_files"] == []
        assert any("does not exist" in rec.message for rec in caplog.records)
