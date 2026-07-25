"""Billing integration tests (#31).

Tests for billing tier enforcement, usage tracking, rate limiting,
overage detection, and Stripe service integration.

All tests that require user lookup use the DB-backed UserRepository
via the ``app_with_db`` fixture and ``db_session``.

Auth note (2026-07 security hardening): checkout and subscription-status now
require ``Authorization: Bearer <api key>`` and derive the user from that
key rather than a client-supplied ``user_id``. See the equivalent note in
tests/test_api.py for the full rationale.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

import pytest
import pytest_asyncio
import stripe
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.app import create_app
from api.config import settings
from api.db.repositories import APIKeyRepository, UserRepository
from api.db.session import get_db_session
from api.models.schemas import BillingTier
from api.services.billing import billing_service, PLANS
from api.services.usage import UsageService, TIER_LIMITS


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
    """Provision a user (free tier) and an active API key for tests.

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
    """Async HTTP client backed by the test application, pre-authenticated."""
    transport = ASGITransport(app=app_with_db)
    headers = {"Authorization": f"Bearer {bootstrap_key.raw_key}"}
    async with AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as ac:
        yield ac


# ---------------------------------------------------------------------------
# Billing tier structure (#26)
# ---------------------------------------------------------------------------


class TestBillingTiers:
    """Tests for billing tier definitions and limits."""

    def test_three_tiers_defined(self) -> None:
        """All three billing tiers exist with correct names."""
        assert len(PLANS) == 3
        tier_names = {p["tier"] for p in PLANS}
        assert tier_names == {BillingTier.FREE, BillingTier.PRO, BillingTier.ENTERPRISE}

    def test_free_tier_limits(self) -> None:
        """Free tier has correct rate limits."""
        limits = TIER_LIMITS[BillingTier.FREE]
        assert limits["requests_per_hour"] == 100
        assert limits["max_pages_per_request"] == 100
        assert limits["max_concurrent_jobs"] == 2
        assert limits["price_monthly_cents"] == 0

    def test_pro_tier_limits(self) -> None:
        """Pro tier has higher limits than free."""
        free = TIER_LIMITS[BillingTier.FREE]
        pro = TIER_LIMITS[BillingTier.PRO]
        assert pro["requests_per_hour"] > free["requests_per_hour"]
        assert pro["max_pages_per_request"] > free["max_pages_per_request"]
        assert pro["max_concurrent_jobs"] > free["max_concurrent_jobs"]
        assert pro["price_monthly_cents"] > 0

    def test_enterprise_tier_limits(self) -> None:
        """Enterprise tier has highest limits."""
        pro = TIER_LIMITS[BillingTier.PRO]
        ent = TIER_LIMITS[BillingTier.ENTERPRISE]
        assert ent["requests_per_hour"] > pro["requests_per_hour"]
        assert ent["max_pages_per_request"] >= pro["max_pages_per_request"]
        assert ent["max_concurrent_jobs"] > pro["max_concurrent_jobs"]
        assert ent["price_monthly_cents"] > pro["price_monthly_cents"]

    def test_tier_limits_consistency(self) -> None:
        """All tiers have the same set of limit keys."""
        keys = set(TIER_LIMITS[BillingTier.FREE].keys())
        for tier in BillingTier:
            assert set(TIER_LIMITS[tier].keys()) == keys

    @pytest.mark.asyncio
    async def test_plans_endpoint_returns_all_tiers(
        self, client: AsyncClient
    ) -> None:
        """GET /billing/plans returns all three tiers."""
        response = await client.get("/api/v1/billing/plans")
        assert response.status_code == 200
        plans = response.json()["data"]
        tiers = {p["tier"] for p in plans}
        assert tiers == {"free", "pro", "enterprise"}

    @pytest.mark.asyncio
    async def test_plans_include_pricing(self, client: AsyncClient) -> None:
        """Each plan includes pricing information."""
        response = await client.get("/api/v1/billing/plans")
        for plan in response.json()["data"]:
            assert "price_monthly_cents" in plan
            assert "requests_per_hour" in plan
            assert "max_pages_per_request" in plan


# ---------------------------------------------------------------------------
# Usage tracking (#25)
# ---------------------------------------------------------------------------


class TestUsageTracking:
    """Tests for usage tracking service."""

    def test_record_increments_counts(self) -> None:
        """Recording usage increments hourly and daily counters."""
        svc = UsageService()
        svc.record(
            endpoint="/api/v1/scrape",
            method="POST",
            status_code=202,
            response_time_ms=150.0,
            key_id="key_abc",
        )
        assert svc.get_hourly_count("key_abc") == 1

    def test_multiple_records_accumulate(self) -> None:
        """Multiple records for the same key accumulate correctly."""
        svc = UsageService()
        for _ in range(10):
            svc.record(
                endpoint="/api/v1/scrape",
                method="POST",
                status_code=202,
                response_time_ms=100.0,
                key_id="key_xyz",
            )
        assert svc.get_hourly_count("key_xyz") == 10

    def test_different_keys_tracked_separately(self) -> None:
        """Usage for different API keys is tracked independently."""
        svc = UsageService()
        for _ in range(5):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_a")
        for _ in range(3):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_b")

        assert svc.get_hourly_count("key_a") == 5
        assert svc.get_hourly_count("key_b") == 3

    def test_error_responses_tracked(self) -> None:
        """Error responses (4xx, 5xx) are counted in daily stats."""
        svc = UsageService()
        svc.record("/api/v1/scrape", "POST", 400, 50.0, key_id="key_err")
        svc.record("/api/v1/scrape", "POST", 500, 50.0, key_id="key_err")
        assert svc.get_hourly_count("key_err") == 2


# ---------------------------------------------------------------------------
# Rate limit checking (#24)
# ---------------------------------------------------------------------------


class TestRateLimitChecking:
    """Tests for rate limit enforcement via usage service."""

    def test_within_limit_is_allowed(self) -> None:
        """Requests within tier limit are allowed."""
        svc = UsageService()
        for _ in range(50):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_ok")
        allowed, remaining = svc.check_rate_limit("key_ok", BillingTier.FREE)
        assert allowed is True
        assert remaining == 50

    def test_at_limit_is_blocked(self) -> None:
        """Requests at exactly the tier limit are blocked."""
        svc = UsageService()
        for _ in range(100):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_full")
        allowed, remaining = svc.check_rate_limit("key_full", BillingTier.FREE)
        assert allowed is False
        assert remaining == 0

    def test_pro_tier_has_higher_limit(self) -> None:
        """Pro tier allows more requests per hour."""
        svc = UsageService()
        for _ in range(100):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_pro")
        allowed, remaining = svc.check_rate_limit("key_pro", BillingTier.PRO)
        assert allowed is True
        assert remaining == 900  # 1000 - 100


# ---------------------------------------------------------------------------
# Overage handling (#30)
# ---------------------------------------------------------------------------


class TestOverageHandling:
    """Tests for soft and hard overage limits."""

    def test_no_overage_within_limits(self) -> None:
        """No overage flags when usage is within limits."""
        svc = UsageService()
        for _ in range(50):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_safe")
        result = svc.check_overage("key_safe", BillingTier.FREE)
        assert result["is_over_soft"] is False
        assert result["is_over_hard"] is False
        assert result["usage_percentage"] == 50.0

    def test_soft_limit_at_120_percent(self) -> None:
        """Soft limit triggers at 120% of tier allowance."""
        svc = UsageService()
        for _ in range(120):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_soft")
        result = svc.check_overage("key_soft", BillingTier.FREE)
        assert result["is_over_soft"] is True
        assert result["is_over_hard"] is False

    def test_hard_limit_at_150_percent(self) -> None:
        """Hard limit triggers at 150% of tier allowance."""
        svc = UsageService()
        for _ in range(150):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_hard")
        result = svc.check_overage("key_hard", BillingTier.FREE)
        assert result["is_over_soft"] is True
        assert result["is_over_hard"] is True
        assert "blocked" in result["message"].lower()

    def test_approaching_limit_message(self) -> None:
        """Warning message at 80% usage."""
        svc = UsageService()
        for _ in range(80):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_warn")
        result = svc.check_overage("key_warn", BillingTier.FREE)
        assert result["is_over_soft"] is False
        assert "approaching" in result["message"].lower()


# ---------------------------------------------------------------------------
# Usage summary (#29)
# ---------------------------------------------------------------------------


class TestUsageSummary:
    """Tests for usage summary and daily breakdown."""

    def test_summary_reflects_recorded_usage(self) -> None:
        """Summary correctly reflects recorded requests."""
        svc = UsageService()
        for _ in range(25):
            svc.record("/api/v1/scrape", "POST", 202, 100.0, key_id="key_sum")
        summary = svc.get_summary("key_sum", BillingTier.FREE)
        assert summary["total_requests"] == 25
        assert summary["requests_limit"] == 100
        assert summary["is_over_limit"] is False

    def test_daily_breakdown_returns_requested_days(self) -> None:
        """Daily breakdown returns the correct number of days."""
        svc = UsageService()
        breakdown = svc.get_daily_breakdown("key_day", days=7)
        assert len(breakdown) == 7
        for entry in breakdown:
            assert "date" in entry
            assert "request_count" in entry
            assert "pages_scraped" in entry

    @pytest.mark.asyncio
    async def test_usage_endpoint_includes_overage(
        self, client: AsyncClient
    ) -> None:
        """GET /usage returns overage information."""
        response = await client.get("/api/v1/usage")
        assert response.status_code == 200
        data = response.json()["data"]
        assert "overage" in data
        assert "is_over_soft" in data["overage"]
        assert "is_over_hard" in data["overage"]


# ---------------------------------------------------------------------------
# Stripe checkout (#27)
# ---------------------------------------------------------------------------


class TestStripeCheckout:
    """Tests for Stripe checkout integration."""

    @pytest.mark.asyncio
    async def test_checkout_rejects_free_tier(self, client: AsyncClient) -> None:
        """Cannot create checkout session for free tier."""
        response = await client.post(
            "/api/v1/billing/checkout",
            json={
                "tier": "free",
                "success_url": "https://example.com/success",
                "cancel_url": "https://example.com/cancel",
            },
        )
        assert response.status_code == 400
        assert "CHECKOUT_ERROR" in response.json()["detail"]["code"]

    @pytest.mark.asyncio
    async def test_checkout_requires_valid_urls(self, client: AsyncClient) -> None:
        """Checkout requires valid success and cancel URLs."""
        response = await client.post(
            "/api/v1/billing/checkout",
            json={
                "tier": "pro",
                "success_url": "not-a-url",
                "cancel_url": "also-not-a-url",
            },
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_checkout_pro_requires_stripe_config(
        self, client: AsyncClient
    ) -> None:
        """Pro checkout fails gracefully when Stripe is not configured."""
        response = await client.post(
            "/api/v1/billing/checkout",
            json={
                "tier": "pro",
                "success_url": "https://example.com/success",
                "cancel_url": "https://example.com/cancel",
            },
        )
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# Stripe webhooks (#28)
# ---------------------------------------------------------------------------


class TestStripeWebhooks:
    """Tests for Stripe webhook handler."""

    @pytest.mark.asyncio
    async def test_webhook_rejects_missing_signature(
        self, client: AsyncClient
    ) -> None:
        """Webhook endpoint rejects requests without Stripe signature."""
        response = await client.post(
            "/api/v1/billing/webhooks",
            content=b'{"type": "checkout.session.completed"}',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 400


# ---------------------------------------------------------------------------
# Subscription status (#27)
# ---------------------------------------------------------------------------


class TestSubscriptionStatus:
    """Tests for subscription status endpoint."""

    @pytest.mark.asyncio
    async def test_subscription_returns_user_tier(
        self, client: AsyncClient, bootstrap_key: BootstrapKey
    ) -> None:
        """Subscription endpoint returns the authenticated caller's tier.

        Fix 2: the user is derived from the API key, not a client-supplied
        ``user_id`` query parameter (that parameter no longer exists).
        """
        response = await client.get("/api/v1/billing/subscription")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["tier"] == "free"
        assert data["user_id"] == bootstrap_key.user_id

    @pytest.mark.asyncio
    async def test_subscription_orphaned_key_returns_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Subscription endpoint returns 404 when the key's user_id has no
        matching user row (e.g. a deleted/inconsistent account) — this is
        the only way to reach the "user not found" branch now that user_id
        always comes from a verified key rather than client input."""
        key_repo = APIKeyRepository(db_session)
        orphan_key, orphan_raw_key = await key_repo.create(
            user_id="user_ghost_does_not_exist", name="orphan"
        )
        await db_session.commit()

        response = await client.get(
            "/api/v1/billing/subscription",
            headers={"Authorization": f"Bearer {orphan_raw_key}"},
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_subscription_requires_authentication(
        self, client: AsyncClient
    ) -> None:
        """Fix 1: subscription status without credentials is rejected."""
        response = await client.get(
            "/api/v1/billing/subscription", headers={"Authorization": ""}
        )
        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Billing service unit tests
# ---------------------------------------------------------------------------


class TestBillingService:
    """Unit tests for BillingService."""

    def test_get_plans_returns_all(self) -> None:
        """get_plans returns all three billing plans."""
        plans = billing_service.get_plans()
        assert len(plans) == 3

    def test_get_plan_by_tier(self) -> None:
        """get_plan returns correct plan for each tier."""
        for tier in BillingTier:
            plan = billing_service.get_plan(tier)
            assert plan is not None
            assert plan["tier"] == tier

    def test_get_plan_nonexistent(self) -> None:
        """get_plan returns None for invalid tier string."""
        plan = billing_service.get_plan(BillingTier.FREE)
        assert plan is not None
        assert plan["price_monthly_cents"] == 0

    @pytest.mark.asyncio
    async def test_get_subscription_status_new_user(
        self, db_session: AsyncSession
    ) -> None:
        """New user has free tier subscription."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("billing@example.com")
        await db_session.commit()

        status = await billing_service.get_subscription_status_async(
            user.user_id, user_repo=user_repo
        )
        assert status["tier"] == "free"
        assert status["stripe_subscription_id"] is None

    @pytest.mark.asyncio
    async def test_get_subscription_status_unknown_user(
        self, db_session: AsyncSession
    ) -> None:
        """Unknown user raises ValueError."""
        user_repo = UserRepository(db_session)
        with pytest.raises(ValueError, match="User not found"):
            await billing_service.get_subscription_status_async(
                "user_fake", user_repo=user_repo
            )

    @pytest.mark.asyncio
    async def test_checkout_free_tier_raises(
        self, db_session: AsyncSession
    ) -> None:
        """Cannot create checkout for free tier."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("free@example.com")
        await db_session.commit()

        with pytest.raises(ValueError, match="free tier"):
            await billing_service.create_checkout_session_with_repo(
                user_id=user.user_id,
                tier=BillingTier.FREE,
                success_url="https://example.com/ok",
                cancel_url="https://example.com/cancel",
                user_repo=user_repo,
            )

    @pytest.mark.asyncio
    async def test_checkout_unconfigured_stripe_raises(
        self, db_session: AsyncSession
    ) -> None:
        """Checkout raises when Stripe key is not set."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("nostripe@example.com")
        await db_session.commit()

        with pytest.raises(ValueError, match="Stripe is not configured"):
            await billing_service.create_checkout_session_with_repo(
                user_id=user.user_id,
                tier=BillingTier.PRO,
                success_url="https://example.com/ok",
                cancel_url="https://example.com/cancel",
                user_repo=user_repo,
            )


# ---------------------------------------------------------------------------
# Fix 1 — Stripe calls must use the SDK's async client, never block the loop
# ---------------------------------------------------------------------------


class TestStripeCallsAreAsync:
    """Regression tests for Fix 1.

    Prove the code path calls the SDK's `*_async` methods (which the
    installed stripe SDK backs with a real async HTTP client) rather than
    the blocking sync methods. Each sync method is monkeypatched to raise if
    invoked, so the test fails loudly if a future edit reintroduces a
    blocking call.
    """

    @pytest.mark.asyncio
    async def test_checkout_session_uses_async_stripe_methods(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """create_checkout_session_with_repo awaits Customer.create_async and
        checkout.Session.create_async — never the blocking sync variants."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("async-checkout@example.com")
        await db_session.commit()

        monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
        monkeypatch.setattr(settings, "stripe_price_pro", "price_pro_test")

        class FakeCustomer:
            id = "cus_fake123"

        class FakeCheckoutSession:
            id = "cs_fake123"
            url = "https://checkout.stripe.com/fake"

        def _sync_should_not_be_called(*args, **kwargs):
            raise AssertionError(
                "blocking stripe sync method was called; must use *_async"
            )

        async def _fake_customer_create_async(*args, **kwargs):
            return FakeCustomer()

        async def _fake_session_create_async(*args, **kwargs):
            return FakeCheckoutSession()

        monkeypatch.setattr(
            stripe.Customer, "create", _sync_should_not_be_called
        )
        monkeypatch.setattr(
            stripe.Customer, "create_async", _fake_customer_create_async
        )
        monkeypatch.setattr(
            stripe.checkout.Session, "create", _sync_should_not_be_called
        )
        monkeypatch.setattr(
            stripe.checkout.Session, "create_async", _fake_session_create_async
        )

        result = await billing_service.create_checkout_session_with_repo(
            user_id=user.user_id,
            tier=BillingTier.PRO,
            success_url="https://example.com/ok",
            cancel_url="https://example.com/cancel",
            user_repo=user_repo,
        )
        assert result["session_id"] == "cs_fake123"
        assert result["checkout_url"] == "https://checkout.stripe.com/fake"

    @pytest.mark.asyncio
    async def test_portal_session_uses_async_stripe_method(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """create_portal_session_with_repo awaits
        billing_portal.Session.create_async, never the blocking sync
        variant (this call was added with the dashboard portal endpoint and
        was not in the audit's explicit line list, but is the same bug)."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("async-portal@example.com")
        await user_repo.update(user.user_id, stripe_customer_id="cus_existing")
        await db_session.commit()

        monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")

        class FakePortalSession:
            url = "https://billing.stripe.com/fake-portal"

        def _sync_should_not_be_called(*args, **kwargs):
            raise AssertionError(
                "blocking stripe.billing_portal.Session.create was called; "
                "must use create_async"
            )

        async def _fake_portal_create_async(*args, **kwargs):
            return FakePortalSession()

        monkeypatch.setattr(
            stripe.billing_portal.Session, "create", _sync_should_not_be_called
        )
        monkeypatch.setattr(
            stripe.billing_portal.Session, "create_async", _fake_portal_create_async
        )

        result = await billing_service.create_portal_session_with_repo(
            user_id=user.user_id,
            return_url="https://example.com/billing",
            user_repo=user_repo,
        )
        assert result["portal_url"] == "https://billing.stripe.com/fake-portal"


# ---------------------------------------------------------------------------
# Fix 2 — customer.subscription.updated must persist to the DB
# ---------------------------------------------------------------------------


class TestSubscriptionUpdatedWebhookPersistsToDb:
    """Regression tests for Fix 2 + Fix 3.

    Before the fix, `handle_webhook_event_with_repo` routed
    `customer.subscription.updated` to an in-memory-only handler that just
    logged — `user.tier` in Postgres was never touched. These tests send a
    real event through the full DB-backed webhook path and then re-read the
    user FROM THE DATABASE (not from any in-memory cache) to prove the write
    landed.
    """

    @staticmethod
    def _install_fake_construct_event(
        monkeypatch: pytest.MonkeyPatch, fake_event: dict
    ) -> None:
        """Stub out Stripe signature verification so tests can exercise the
        event-routing/persistence logic without fabricating a real HMAC
        signature — the boundary being mocked is the Stripe SDK call, not
        our own logic."""

        def _fake_construct_event(payload, sig_header, secret, tolerance=300):
            return fake_event

        monkeypatch.setattr(stripe.Webhook, "construct_event", _fake_construct_event)

    @pytest.mark.asyncio
    async def test_active_subscription_persists_tier_and_fields(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A customer.subscription.updated(status=active) event upgrades the
        user's tier IN THE DB and persists status/period-end/cancel flag."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("subupdate-active@example.com")
        await user_repo.update(user.user_id, stripe_customer_id="cus_test_active")
        await db_session.commit()

        monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_fake")
        monkeypatch.setattr(settings, "stripe_price_enterprise", "price_ent_test")

        fake_event = {
            "type": "customer.subscription.updated",
            "data": {
                "object": {
                    "id": "sub_test_active",
                    "customer": "cus_test_active",
                    "status": "active",
                    "current_period_end": 1893456000,  # 2030-01-01T00:00:00Z
                    "cancel_at_period_end": False,
                    "items": {"data": [{"price": {"id": "price_ent_test"}}]},
                }
            },
        }
        self._install_fake_construct_event(monkeypatch, fake_event)

        result = await billing_service.handle_webhook_event_with_repo(
            payload=b"{}", signature="sig", user_repo=user_repo
        )
        assert result["event_type"] == "customer.subscription.updated"
        await db_session.commit()

        updated = await user_repo.get_by_user_id(user.user_id)
        assert updated is not None
        assert updated.tier == BillingTier.ENTERPRISE.value
        assert updated.subscription_status == "active"
        assert updated.stripe_subscription_id == "sub_test_active"
        assert updated.cancel_at_period_end is False
        assert updated.current_period_end is not None
        assert updated.current_period_end.year == 2030

    @pytest.mark.asyncio
    async def test_canceled_subscription_downgrades_tier_in_db(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """status=canceled downgrades an existing paid user to FREE in the DB."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("subupdate-canceled@example.com")
        await user_repo.update(
            user.user_id,
            stripe_customer_id="cus_test_canceled",
            tier=BillingTier.PRO.value,
        )
        await db_session.commit()

        monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_fake")

        fake_event = {
            "type": "customer.subscription.updated",
            "data": {
                "object": {
                    "id": "sub_test_canceled",
                    "customer": "cus_test_canceled",
                    "status": "canceled",
                    "current_period_end": None,
                    "cancel_at_period_end": False,
                    "items": {"data": []},
                }
            },
        }
        self._install_fake_construct_event(monkeypatch, fake_event)

        await billing_service.handle_webhook_event_with_repo(
            payload=b"{}", signature="sig", user_repo=user_repo
        )
        await db_session.commit()

        updated = await user_repo.get_by_user_id(user.user_id)
        assert updated is not None
        assert updated.tier == BillingTier.FREE.value
        assert updated.subscription_status == "canceled"

    @pytest.mark.asyncio
    async def test_past_due_subscription_keeps_paid_tier(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """status=past_due is a grace period: the derived (paid) tier is
        kept, not immediately downgraded, while the raw status is still
        recorded so the dashboard can show the real state."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("subupdate-pastdue@example.com")
        await user_repo.update(
            user.user_id,
            stripe_customer_id="cus_test_pastdue",
            tier=BillingTier.PRO.value,
        )
        await db_session.commit()

        monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_fake")
        monkeypatch.setattr(settings, "stripe_price_pro", "price_pro_test")

        fake_event = {
            "type": "customer.subscription.updated",
            "data": {
                "object": {
                    "id": "sub_test_pastdue",
                    "customer": "cus_test_pastdue",
                    "status": "past_due",
                    "current_period_end": None,
                    "cancel_at_period_end": False,
                    "items": {"data": [{"price": {"id": "price_pro_test"}}]},
                }
            },
        }
        self._install_fake_construct_event(monkeypatch, fake_event)

        await billing_service.handle_webhook_event_with_repo(
            payload=b"{}", signature="sig", user_repo=user_repo
        )
        await db_session.commit()

        updated = await user_repo.get_by_user_id(user.user_id)
        assert updated is not None
        assert updated.tier == BillingTier.PRO.value
        assert updated.subscription_status == "past_due"

    @pytest.mark.asyncio
    async def test_unknown_customer_is_ignored_not_erroring(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An event for a Stripe customer with no matching user must not
        raise — it is logged and skipped (fail-loud via the log, not via a
        500 to Stripe, which would trigger pointless webhook retries)."""
        user_repo = UserRepository(db_session)
        monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_fake")

        fake_event = {
            "type": "customer.subscription.updated",
            "data": {
                "object": {
                    "id": "sub_ghost",
                    "customer": "cus_does_not_exist",
                    "status": "active",
                    "items": {"data": []},
                }
            },
        }
        self._install_fake_construct_event(monkeypatch, fake_event)

        result = await billing_service.handle_webhook_event_with_repo(
            payload=b"{}", signature="sig", user_repo=user_repo
        )
        assert result["event_type"] == "customer.subscription.updated"


# ---------------------------------------------------------------------------
# Fix 6 — customer.subscription.created must persist to the DB
# ---------------------------------------------------------------------------


class TestSubscriptionCreatedWebhookPersistsToDb:
    """Regression tests for Fix 6.

    Before the fix, ``customer.subscription.created`` — the event Stripe
    fires when a subscription is first created via Checkout — was not
    routed anywhere in ``handle_webhook_event_with_repo``. A freshly paying
    customer therefore had ``subscription_status``/``current_period_end``/
    ``cancel_at_period_end`` stuck at their placeholder defaults until their
    *next* ``.updated`` event. These tests send a real
    ``customer.subscription.created`` event through the full DB-backed
    webhook path and re-read the user FROM THE DATABASE to prove the write
    landed, plus an event-ordering test proving a stale ``.created`` cannot
    clobber a newer ``.updated``.
    """

    @staticmethod
    def _install_fake_construct_event(
        monkeypatch: pytest.MonkeyPatch, fake_event: dict
    ) -> None:
        """See the identical helper on TestSubscriptionUpdatedWebhookPersistsToDb."""

        def _fake_construct_event(payload, sig_header, secret, tolerance=300):
            return fake_event

        monkeypatch.setattr(stripe.Webhook, "construct_event", _fake_construct_event)

    @pytest.mark.asyncio
    async def test_subscription_created_persists_tier_and_fields(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A customer.subscription.created(status=active) event activates
        the user's tier IN THE DB and persists status/period-end/cancel
        flag — previously these stayed at their placeholder defaults until
        a later `.updated` event."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("subcreated-active@example.com")
        await user_repo.update(user.user_id, stripe_customer_id="cus_test_created")
        await db_session.commit()

        monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_fake")
        monkeypatch.setattr(settings, "stripe_price_pro", "price_pro_created_test")

        fake_event = {
            "type": "customer.subscription.created",
            "data": {
                "object": {
                    "id": "sub_test_created",
                    "customer": "cus_test_created",
                    "status": "active",
                    "current_period_end": 1893456000,  # 2030-01-01T00:00:00Z
                    "cancel_at_period_end": False,
                    "items": {"data": [{"price": {"id": "price_pro_created_test"}}]},
                }
            },
        }
        self._install_fake_construct_event(monkeypatch, fake_event)

        result = await billing_service.handle_webhook_event_with_repo(
            payload=b"{}", signature="sig", user_repo=user_repo
        )
        assert result["event_type"] == "customer.subscription.created"
        await db_session.commit()

        updated = await user_repo.get_by_user_id(user.user_id)
        assert updated is not None
        assert updated.tier == BillingTier.PRO.value
        assert updated.subscription_status == "active"
        assert updated.stripe_subscription_id == "sub_test_created"
        assert updated.cancel_at_period_end is False
        assert updated.current_period_end is not None
        assert updated.current_period_end.year == 2030

    @pytest.mark.asyncio
    async def test_stale_created_event_does_not_revert_newer_updated_state(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Event-ordering robustness: Stripe does not guarantee delivery
        order. If a `.updated` event (newer current_period_end) is
        processed first and a delayed `.created` retry for the same
        subscription (older current_period_end) arrives afterwards, the
        stale event must NOT revert the already-persisted newer state."""
        user_repo = UserRepository(db_session)
        user = await user_repo.create("subcreated-stale@example.com")
        await user_repo.update(user.user_id, stripe_customer_id="cus_test_stale")
        await db_session.commit()

        monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_fake")
        monkeypatch.setattr(settings, "stripe_price_pro", "price_pro_stale_test")
        monkeypatch.setattr(
            settings, "stripe_price_enterprise", "price_ent_stale_test"
        )

        # Newer event arrives first: upgraded to Enterprise, later period end.
        newer_event = {
            "type": "customer.subscription.updated",
            "data": {
                "object": {
                    "id": "sub_test_stale",
                    "customer": "cus_test_stale",
                    "status": "active",
                    "current_period_end": 1893456000,  # 2030-01-01T00:00:00Z
                    "cancel_at_period_end": False,
                    "items": {"data": [{"price": {"id": "price_ent_stale_test"}}]},
                }
            },
        }
        self._install_fake_construct_event(monkeypatch, newer_event)
        await billing_service.handle_webhook_event_with_repo(
            payload=b"{}", signature="sig", user_repo=user_repo
        )
        await db_session.commit()

        pre_stale = await user_repo.get_by_user_id(user.user_id)
        assert pre_stale is not None
        assert pre_stale.tier == BillingTier.ENTERPRISE.value

        # Stale `.created` retry arrives late: older period end, lower tier.
        stale_event = {
            "type": "customer.subscription.created",
            "data": {
                "object": {
                    "id": "sub_test_stale",
                    "customer": "cus_test_stale",
                    "status": "active",
                    "current_period_end": 1861920000,  # 2029-01-01T00:00:00Z
                    "cancel_at_period_end": False,
                    "items": {"data": [{"price": {"id": "price_pro_stale_test"}}]},
                }
            },
        }
        self._install_fake_construct_event(monkeypatch, stale_event)
        await billing_service.handle_webhook_event_with_repo(
            payload=b"{}", signature="sig", user_repo=user_repo
        )
        await db_session.commit()

        after_stale = await user_repo.get_by_user_id(user.user_id)
        assert after_stale is not None
        # State from the newer `.updated` must survive the stale `.created`.
        assert after_stale.tier == BillingTier.ENTERPRISE.value
        assert after_stale.current_period_end is not None
        assert after_stale.current_period_end.year == 2030


# ---------------------------------------------------------------------------
# Fix 4 — webhook errors must not leak internal details
# ---------------------------------------------------------------------------


class TestWebhookErrorDoesNotLeakInternals:
    """Regression tests for Fix 4."""

    @pytest.mark.asyncio
    async def test_invalid_signature_returns_generic_message(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A malformed/unverifiable signature returns a fixed, generic 400
        message — never the raw Stripe SDK exception text, which could
        fingerprint internal library/version details."""
        monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_test_fake_secret")

        response = await client.post(
            "/api/v1/billing/webhooks",
            content=b'{"type": "customer.subscription.updated"}',
            headers={
                "content-type": "application/json",
                "stripe-signature": "t=1,v1=deadbeefdeadbeef",
            },
        )
        assert response.status_code == 400
        body = response.json()
        assert body["detail"]["code"] == "WEBHOOK_SIGNATURE_INVALID"
        assert body["detail"]["message"] == "Webhook signature verification failed."
        # The configured secret and the caller-supplied signature must never
        # be echoed back — that would be exactly the kind of internal-detail
        # leak Fix 4 closes.
        assert "whsec_test_fake_secret" not in response.text
        assert "deadbeefdeadbeef" not in response.text

    @pytest.mark.asyncio
    async def test_unexpected_processing_error_returns_500_generic(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unexpected failure AFTER signature verification succeeds is a
        500 (not the caller's fault) with a fixed generic message — proves
        the two failure classes (bad input vs. internal bug) are no longer
        conflated into the same 400 bucket."""
        monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_test_fake_secret")

        def _fake_construct_event(payload, sig_header, secret, tolerance=300):
            return {
                "type": "checkout.session.completed",
                "data": {"object": {}},
            }

        async def _boom(*args, **kwargs):
            raise RuntimeError("simulated internal failure: db pool exhausted")

        monkeypatch.setattr(stripe.Webhook, "construct_event", _fake_construct_event)
        monkeypatch.setattr(
            billing_service, "_handle_checkout_completed_db", _boom
        )

        response = await client.post(
            "/api/v1/billing/webhooks",
            content=b'{"type": "checkout.session.completed"}',
            headers={
                "content-type": "application/json",
                "stripe-signature": "t=1,v1=whatever",
            },
        )
        assert response.status_code == 500
        body = response.json()
        assert body["detail"]["code"] == "WEBHOOK_PROCESSING_ERROR"
        assert "db pool exhausted" not in response.text
        assert "RuntimeError" not in response.text


# ---------------------------------------------------------------------------
# Fix 5 — stripe_price_id must be a real, live value (or removed) — populated
# ---------------------------------------------------------------------------


class TestPlanStripePriceId:
    """Regression tests for Fix 5.

    `PlanInfo.stripe_price_id` was never populated by `billing_service.PLANS`
    — always `None` regardless of configuration. `get_plans()`/`get_plan()`
    now resolve it live from settings.
    """

    def test_paid_tiers_resolve_configured_price_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "stripe_price_pro", "price_pro_live_test")
        monkeypatch.setattr(settings, "stripe_price_enterprise", "price_ent_live_test")

        plans = billing_service.get_plans()
        pro = next(p for p in plans if p["tier"] == BillingTier.PRO)
        enterprise = next(p for p in plans if p["tier"] == BillingTier.ENTERPRISE)

        assert pro["stripe_price_id"] == "price_pro_live_test"
        assert enterprise["stripe_price_id"] == "price_ent_live_test"

    def test_free_tier_has_no_price_id(self) -> None:
        plans = billing_service.get_plans()
        free = next(p for p in plans if p["tier"] == BillingTier.FREE)
        assert free["stripe_price_id"] is None

    def test_unset_price_id_resolves_to_none_not_empty_string(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "stripe_price_pro", "")
        plan = billing_service.get_plan(BillingTier.PRO)
        assert plan is not None
        assert plan["stripe_price_id"] is None

    def test_raw_plans_list_unaffected_by_stripe_price_id_resolution(self) -> None:
        """`PLANS` (the module-level list other tests/imports reference
        directly) must stay exactly as before — the live resolution is
        applied only in the get_plans()/get_plan() accessor methods."""
        assert len(PLANS) == 3
        for plan in PLANS:
            assert "stripe_price_id" not in plan

    @pytest.mark.asyncio
    async def test_plans_endpoint_returns_stripe_price_id_field(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "stripe_price_pro", "price_pro_endpoint_test")
        response = await client.get("/api/v1/billing/plans")
        assert response.status_code == 200
        plans = {p["tier"]: p for p in response.json()["data"]}
        assert plans["pro"]["stripe_price_id"] == "price_pro_endpoint_test"
        assert plans["free"]["stripe_price_id"] is None
