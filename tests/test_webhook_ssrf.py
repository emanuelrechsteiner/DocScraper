"""Unit tests for the SSRF guard integration in WebhookService (Fix 4a).

No real network calls are made: the rejection path never reaches httpx at
all (the guard raises first), and the acceptance path uses a literal public
IP (bypassing DNS) plus a fake ``httpx.AsyncClient`` stand-in so delivery
never leaves the process — per testing-quality.md, unit tests must not call
real external services.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from api.models.schemas import JobStatus
from api.services.webhook import WebhookService


class _RefusingAsyncClient:
    """Stand-in for httpx.AsyncClient that fails the test if ever used."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError(
            "httpx.AsyncClient should never be constructed for a URL the "
            "SSRF guard rejects — the guard must raise first"
        )


class _FakeResponse:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "error", request=httpx.Request("POST", "https://x/"), response=None
            )


class _FakeAsyncClient:
    """Records constructor kwargs and the last POST call; never touches the network."""

    last_init_kwargs: dict[str, Any] = {}
    last_post_url: str | None = None

    def __init__(self, *args: object, **kwargs: object) -> None:
        type(self).last_init_kwargs = kwargs

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def post(self, url: str, json: dict | None = None, headers: dict | None = None) -> _FakeResponse:
        type(self).last_post_url = url
        return _FakeResponse(200)


class TestWebhookRejectsPrivateTargets:
    """The guard blocks delivery before any httpx connection is opened."""

    @pytest.mark.asyncio
    async def test_loopback_webhook_url_never_reaches_httpx(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(httpx, "AsyncClient", _RefusingAsyncClient)

        service = WebhookService()
        success = await service.send_job_completed(
            webhook_url="http://127.0.0.1:9999/internal-hook",
            job_id="job_test_loopback",
            status=JobStatus.COMPLETED,
        )

        # Guarded: delivery is reported as failed, logged — never silently
        # swallowed (fail-loud: the failure is observable via the return
        # value and the delivery log below).
        assert success is False

    @pytest.mark.asyncio
    async def test_cloud_metadata_webhook_url_never_reaches_httpx(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(httpx, "AsyncClient", _RefusingAsyncClient)

        service = WebhookService()
        success = await service.send_job_failed(
            webhook_url="http://169.254.169.254/latest/meta-data/",
            job_id="job_test_metadata",
            error_message="scrape failed",
        )
        assert success is False

    @pytest.mark.asyncio
    async def test_rejected_delivery_is_recorded_in_delivery_log(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Failure is logged/recorded, not silently discarded (fail-loud)."""
        monkeypatch.setattr(httpx, "AsyncClient", _RefusingAsyncClient)

        service = WebhookService()
        await service.send_job_completed(
            webhook_url="http://10.0.0.9/hook",
            job_id="job_test_logged",
            status=JobStatus.COMPLETED,
        )
        assert len(service._delivery_log) == 1
        assert service._delivery_log[0]["success"] is False


class TestWebhookAllowsPublicTargets:
    """A public target (literal IP, no DNS needed) is delivered normally."""

    @pytest.mark.asyncio
    async def test_public_ip_webhook_url_is_delivered(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

        service = WebhookService()
        success = await service.send_job_completed(
            webhook_url="https://93.184.216.34/hook",
            job_id="job_test_public",
            status=JobStatus.COMPLETED,
        )
        assert success is True
        assert _FakeAsyncClient.last_post_url == "https://93.184.216.34/hook"

    @pytest.mark.asyncio
    async def test_redirects_are_explicitly_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fix 4a: redirects are disabled rather than followed-and-guarded
        per hop, so httpx never makes a second, unvalidated connection."""
        monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

        service = WebhookService()
        await service.send_job_completed(
            webhook_url="https://93.184.216.34/hook",
            job_id="job_test_redirects",
            status=JobStatus.COMPLETED,
        )
        assert _FakeAsyncClient.last_init_kwargs.get("follow_redirects") is False
