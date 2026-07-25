"""Stripe billing service (#26, #27, #28).

Handles subscription checkout, webhook processing, and plan management.
See ADR-006 for design rationale.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from ..config import settings
from ..models.schemas import BillingTier
from .auth_service import auth_service
from .usage import TIER_LIMITS

if TYPE_CHECKING:
    from ..db.repositories import UserRepository

logger = logging.getLogger(__name__)


# Billing plan definitions (#26)
PLANS: list[dict[str, Any]] = [
    {
        "tier": BillingTier.FREE,
        "name": "Free",
        "description": "For evaluation and small projects",
        **TIER_LIMITS[BillingTier.FREE],
    },
    {
        "tier": BillingTier.PRO,
        "name": "Pro",
        "description": "For production workloads",
        **TIER_LIMITS[BillingTier.PRO],
    },
    {
        "tier": BillingTier.ENTERPRISE,
        "name": "Enterprise",
        "description": "For high-volume and enterprise use",
        **TIER_LIMITS[BillingTier.ENTERPRISE],
    },
]


class BillingService:
    """Manages Stripe subscriptions and billing tier transitions."""

    def __init__(self) -> None:
        self._stripe: Any = None

    def _get_stripe(self) -> Any:
        """Lazy-load Stripe SDK to avoid import errors when key is empty."""
        if self._stripe is None:
            import stripe

            stripe.api_key = settings.stripe_secret_key
            self._stripe = stripe
        return self._stripe

    # Maps a paid tier to the settings attribute holding its live Stripe
    # price ID (#26/Fix 5). FREE has no Stripe price and is never a key here.
    _PRICE_ID_SETTINGS_ATTR: dict[BillingTier, str] = {
        BillingTier.PRO: "stripe_price_pro",
        BillingTier.ENTERPRISE: "stripe_price_enterprise",
    }

    @classmethod
    def _with_live_price_id(cls, plan: dict[str, Any]) -> dict[str, Any]:
        """Return a copy of *plan* with ``stripe_price_id`` resolved live.

        ``PLANS`` is built once at import time, but Stripe price IDs are
        environment configuration (``PARSIFY_STRIPE_PRICE_PRO`` etc.) that
        can legitimately change after import — most visibly in tests that
        monkeypatch ``settings``. Resolving here, the same way
        ``_resolve_tier_from_price_id`` (dashboard checkout router) already
        does, avoids embedding a second, potentially-stale copy of the price
        ID inside the static ``PLANS`` list (Fix 5).

        Args:
            plan: A single entry from ``PLANS``.

        Returns:
            A shallow copy of *plan* with ``stripe_price_id`` set to the
            live-configured Stripe price ID, or ``None`` if unset/not
            applicable to this tier (e.g. FREE).
        """
        attr = cls._PRICE_ID_SETTINGS_ATTR.get(plan["tier"])
        price_id = getattr(settings, attr, "") if attr else ""
        return {**plan, "stripe_price_id": price_id or None}

    def get_plans(self) -> list[dict[str, Any]]:
        """Return all available billing plans, with live Stripe price IDs."""
        return [self._with_live_price_id(plan) for plan in PLANS]

    def get_plan(self, tier: BillingTier) -> Optional[dict[str, Any]]:
        """Return a specific billing plan, with its live Stripe price ID."""
        for plan in PLANS:
            if plan["tier"] == tier:
                return self._with_live_price_id(plan)
        return None

    # ------------------------------------------------------------------
    # In-memory versions (kept for backward compatibility)
    # ------------------------------------------------------------------

    async def create_checkout_session(
        self,
        user_id: str,
        tier: BillingTier,
        success_url: str,
        cancel_url: str,
    ) -> dict[str, str]:
        """Create a Stripe Checkout session (in-memory user lookup).

        Args:
            user_id: The user upgrading.
            tier: Target billing tier.
            success_url: Redirect URL on successful payment.
            cancel_url: Redirect URL on cancellation.

        Returns:
            Dict with checkout_url and session_id.

        Raises:
            ValueError: If tier is FREE or Stripe is not configured.
        """
        if tier == BillingTier.FREE:
            raise ValueError("Cannot create checkout for free tier")

        if not settings.stripe_secret_key:
            raise ValueError(
                "Stripe is not configured. Set PARSIFY_STRIPE_SECRET_KEY."
            )

        stripe = self._get_stripe()

        user = auth_service.get_user(user_id)
        if user is None:
            raise ValueError(f"User not found: {user_id}")

        customer_id = user.stripe_customer_id
        if customer_id is None:
            # Fix 1: awaits the Stripe SDK's own async client method rather
            # than the blocking `create()` — a slow Stripe response no
            # longer stalls the whole event loop. Verified on the installed
            # SDK (stripe==14.4.1): `stripe.Customer.create_async` exists and
            # returns a real coroutine (confirmed via
            # `inspect.iscoroutine(stripe.Customer.create_async(...))`).
            # Async resource methods were introduced in stripe-python 8.10.0
            # (absent in 8.5.0) — requirements.txt's floor is bumped to
            # `stripe>=9.0.0` accordingly so this can never resolve to a
            # pre-async release.
            customer = await stripe.Customer.create_async(
                email=user.email,
                metadata={"parsify_user_id": user_id},
            )
            customer_id = customer.id
            auth_service.update_user(user_id, stripe_customer_id=customer_id)

        price_map = {
            BillingTier.PRO: settings.stripe_price_pro,
            BillingTier.ENTERPRISE: settings.stripe_price_enterprise,
        }
        price_id = price_map.get(tier)
        if not price_id:
            raise ValueError(f"No Stripe price configured for tier: {tier}")

        session = await stripe.checkout.Session.create_async(
            customer=customer_id,
            mode="subscription",
            line_items=[{"price": price_id, "quantity": 1}],
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={"parsify_user_id": user_id, "tier": tier.value},
        )

        logger.info(
            "Created Stripe checkout session %s for user %s (tier: %s)",
            session.id,
            user_id,
            tier.value,
        )
        return {"checkout_url": session.url, "session_id": session.id}

    async def handle_webhook_event(
        self, payload: bytes, signature: str
    ) -> dict[str, str]:
        """Process a Stripe webhook event (in-memory user lookup, #28).

        Args:
            payload: Raw request body bytes.
            signature: Stripe-Signature header value.

        Returns:
            Dict with event type and handling result.

        Raises:
            ValueError: If signature verification fails.
        """
        stripe = self._get_stripe()

        if not settings.stripe_webhook_secret:
            raise ValueError("Stripe webhook secret not configured")

        # Fix 1 (verification): `construct_event` is pure local computation
        # — an HMAC signature check (`WebhookSignature.verify_header`) plus
        # `json.loads` on the already-received payload. It performs no
        # network I/O (confirmed by reading the installed SDK's source via
        # `inspect.getsource`), so unlike the calls above it does NOT block
        # the event loop on Stripe's servers and is intentionally left as a
        # plain synchronous call rather than `asyncio.to_thread(...)`.
        event = stripe.Webhook.construct_event(
            payload, signature, settings.stripe_webhook_secret
        )

        event_type = event["type"]
        logger.info("Processing Stripe webhook: %s", event_type)

        if event_type == "checkout.session.completed":
            await self._handle_checkout_completed(event["data"]["object"])
        elif event_type == "customer.subscription.updated":
            await self._handle_subscription_updated(event["data"]["object"])
        elif event_type == "customer.subscription.deleted":
            await self._handle_subscription_deleted(event["data"]["object"])
        elif event_type == "invoice.payment_failed":
            await self._handle_payment_failed(event["data"]["object"])
        else:
            logger.debug("Unhandled Stripe event: %s", event_type)

        return {"event_type": event_type, "status": "processed"}

    async def _handle_checkout_completed(self, session: dict[str, Any]) -> None:
        """Activate subscription after successful checkout."""
        user_id = session.get("metadata", {}).get("parsify_user_id")
        tier_str = session.get("metadata", {}).get("tier")
        subscription_id = session.get("subscription")

        if user_id and tier_str:
            tier = BillingTier(tier_str)
            auth_service.update_user(
                user_id,
                tier=tier,
                stripe_subscription_id=subscription_id,
            )
            logger.info("Activated %s tier for user %s", tier.value, user_id)

    async def _handle_subscription_updated(
        self, subscription: dict[str, Any]
    ) -> None:
        """Handle subscription changes (upgrades/downgrades)."""
        customer_id = subscription.get("customer")
        status = subscription.get("status")
        logger.info(
            "Subscription updated for customer %s: status=%s",
            customer_id,
            status,
        )

    async def _handle_subscription_deleted(
        self, subscription: dict[str, Any]
    ) -> None:
        """Downgrade user to free tier when subscription is cancelled."""
        customer_id = subscription.get("customer")
        for user in auth_service._users.values():
            if user.stripe_customer_id == customer_id:
                user.tier = BillingTier.FREE
                user.stripe_subscription_id = None
                logger.info("Downgraded user %s to free tier", user.user_id)
                break

    async def _handle_payment_failed(self, invoice: dict[str, Any]) -> None:
        """Log payment failure for monitoring."""
        customer_id = invoice.get("customer")
        logger.warning("Payment failed for customer %s", customer_id)

    def get_subscription_status(self, user_id: str) -> dict[str, Any]:
        """Get the current subscription status for a user (in-memory lookup)."""
        user = auth_service.get_user(user_id)
        if user is None:
            raise ValueError(f"User not found: {user_id}")

        return {
            "user_id": user_id,
            "tier": user.tier.value,
            "stripe_subscription_id": user.stripe_subscription_id,
            "is_active": (
                user.tier != BillingTier.FREE or user.stripe_subscription_id is None
            ),
        }

    # ------------------------------------------------------------------
    # DB-backed versions (used by routers from Phase 3 onward)
    # ------------------------------------------------------------------

    async def create_checkout_session_with_repo(
        self,
        user_id: str,
        tier: BillingTier,
        success_url: str,
        cancel_url: str,
        user_repo: "UserRepository",
    ) -> dict[str, str]:
        """Create a Stripe Checkout session using a DB-backed user repository.

        Args:
            user_id: The user upgrading.
            tier: Target billing tier.
            success_url: Redirect URL on successful payment.
            cancel_url: Redirect URL on cancellation.
            user_repo: Database-backed ``UserRepository`` for this request.

        Returns:
            Dict with checkout_url and session_id.

        Raises:
            ValueError: If tier is FREE or Stripe is not configured.
        """
        if tier == BillingTier.FREE:
            raise ValueError("Cannot create checkout for free tier")

        if not settings.stripe_secret_key:
            raise ValueError(
                "Stripe is not configured. Set PARSIFY_STRIPE_SECRET_KEY."
            )

        stripe = self._get_stripe()

        user = await user_repo.get_by_user_id(user_id)
        if user is None:
            raise ValueError(f"User not found: {user_id}")

        customer_id = user.stripe_customer_id
        if customer_id is None:
            # Fix 1: async SDK method — see the equivalent in-memory version
            # above for the verification evidence.
            customer = await stripe.Customer.create_async(
                email=user.email,
                metadata={"parsify_user_id": user_id},
            )
            customer_id = customer.id
            await user_repo.update(user_id, stripe_customer_id=customer_id)

        price_map = {
            BillingTier.PRO: settings.stripe_price_pro,
            BillingTier.ENTERPRISE: settings.stripe_price_enterprise,
        }
        price_id = price_map.get(tier)
        if not price_id:
            raise ValueError(f"No Stripe price configured for tier: {tier}")

        session = await stripe.checkout.Session.create_async(
            customer=customer_id,
            mode="subscription",
            line_items=[{"price": price_id, "quantity": 1}],
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={"parsify_user_id": user_id, "tier": tier.value},
        )

        logger.info(
            "Created Stripe checkout session %s for user %s (tier: %s)",
            session.id,
            user_id,
            tier.value,
        )
        return {"checkout_url": session.url, "session_id": session.id}

    async def handle_webhook_event_with_repo(
        self,
        payload: bytes,
        signature: str,
        user_repo: "UserRepository",
    ) -> dict[str, str]:
        """Process a Stripe webhook event using a DB-backed user repository (#28).

        Args:
            payload: Raw request body bytes.
            signature: Stripe-Signature header value.
            user_repo: Database-backed ``UserRepository`` for this request.

        Returns:
            Dict with event type and handling result.

        Raises:
            ValueError: If signature verification fails.
        """
        stripe = self._get_stripe()

        if not settings.stripe_webhook_secret:
            raise ValueError("Stripe webhook secret not configured")

        # Fix 1 (verification): pure local HMAC + JSON parsing, no network —
        # see the identical note on the in-memory `handle_webhook_event`.
        event = stripe.Webhook.construct_event(
            payload, signature, settings.stripe_webhook_secret
        )

        event_type = event["type"]
        logger.info("Processing Stripe webhook: %s", event_type)

        if event_type == "checkout.session.completed":
            await self._handle_checkout_completed_db(
                event["data"]["object"], user_repo
            )
        elif event_type in (
            "customer.subscription.created",
            "customer.subscription.updated",
        ):
            # Fix 2: previously routed to `_handle_subscription_updated`,
            # the in-memory-only handler that just logs — plan/tier changes
            # made via the Stripe billing portal never reached Postgres.
            #
            # Fix 6: `customer.subscription.created` — the event Stripe
            # fires when a subscription first comes into existence via
            # Checkout — was entirely unhandled. A `Subscription` event
            # object has the identical shape for `.created` and `.updated`
            # (same status/price/period fields), so both route through the
            # exact same handler rather than duplicating the status -> tier
            # mapping table in a second, potentially-diverging copy. Without
            # this, a freshly paying customer had `subscription_status`,
            # `current_period_end`, and `cancel_at_period_end` stuck at
            # their placeholder defaults until their *next* `.updated`
            # event (a plan change or trial end) — the dashboard showed
            # wrong period/cancellation info despite active payment.
            await self._handle_subscription_updated_db(
                event["data"]["object"], user_repo
            )
        elif event_type == "customer.subscription.deleted":
            await self._handle_subscription_deleted_db(
                event["data"]["object"], user_repo
            )
        elif event_type == "invoice.payment_failed":
            await self._handle_payment_failed(event["data"]["object"])
        else:
            logger.debug("Unhandled Stripe event: %s", event_type)

        return {"event_type": event_type, "status": "processed"}

    async def _handle_checkout_completed_db(
        self,
        session: dict[str, Any],
        user_repo: "UserRepository",
    ) -> None:
        """Activate subscription after successful checkout (DB-backed)."""
        user_id = session.get("metadata", {}).get("parsify_user_id")
        tier_str = session.get("metadata", {}).get("tier")
        subscription_id = session.get("subscription")

        if user_id and tier_str:
            tier = BillingTier(tier_str)
            await user_repo.update(
                user_id,
                tier=tier.value,
                stripe_subscription_id=subscription_id,
            )
            logger.info("Activated %s tier for user %s", tier.value, user_id)

    # Stripe subscription statuses that represent access the user is
    # currently entitled to (Fix 2). See `_handle_subscription_updated_db`
    # docstring for the full status -> tier mapping table and rationale.
    _ENTITLED_STATUSES: frozenset[str] = frozenset({"active", "trialing", "past_due"})
    # Stripe subscription statuses that represent access that has
    # conclusively ended — always downgrade to FREE.
    _TERMINATED_STATUSES: frozenset[str] = frozenset(
        {"canceled", "unpaid", "incomplete_expired"}
    )

    @staticmethod
    def _resolve_tier_from_subscription(
        subscription: dict[str, Any],
    ) -> Optional[BillingTier]:
        """Resolve the BillingTier a Stripe subscription object represents.

        Reads the price ID off the subscription's first line item and maps
        it to a tier via the same ``PARSIFY_STRIPE_PRICE_*`` settings
        ``_resolve_tier_from_price_id`` (dashboard checkout router) already
        uses. FREE has no Stripe price and therefore never matches here.

        Args:
            subscription: The raw Stripe ``Subscription`` event payload.

        Returns:
            The matching BillingTier, or ``None`` if the price ID is
            missing or does not match any configured tier (e.g. a
            legacy/unrecognized price) — callers must not guess in that
            case; they should leave the user's current tier unchanged and
            log a warning.
        """
        items = subscription.get("items", {}).get("data", [])
        if not items:
            return None
        price = items[0].get("price") or {}
        price_id = price.get("id") if isinstance(price, dict) else price
        if not price_id:
            return None
        price_map = {
            settings.stripe_price_pro: BillingTier.PRO,
            settings.stripe_price_enterprise: BillingTier.ENTERPRISE,
        }
        price_map.pop("", None)
        return price_map.get(price_id)

    async def _handle_subscription_updated_db(
        self,
        subscription: dict[str, Any],
        user_repo: "UserRepository",
    ) -> None:
        """Persist a ``customer.subscription.created``/``.updated`` event (Fix 2/3/6).

        Previously ``.updated`` was routed to the in-memory-only
        ``_handle_subscription_updated``, which only logged — a plan change
        made through the Stripe billing portal (``POST
        /dashboard/billing/portal``) never updated ``user.tier`` in
        Postgres, silently leaving the customer over- or under-entitled.
        ``.created`` (the event Stripe fires once, when a subscription is
        first created via Checkout) was not routed anywhere at all (Fix 6).
        Both event types deliver the identical ``Subscription`` object
        shape, so both are handled by this single method rather than
        maintaining a second, potentially-diverging copy of the status ->
        tier mapping below.

        Status -> tier mapping (the full set of subscription statuses Stripe
        may send is wider; every value below is handled explicitly, anything
        else is logged and left untouched as a transient pre-activation
        state — e.g. ``incomplete``, which ``checkout.session.completed``
        already covers once the first payment succeeds):

        | Stripe ``status``   | Tier persisted                          | Why                                                                                          |
        |----------------------|------------------------------------------|-----------------------------------------------------------------------------------------------|
        | ``active``           | Derived from the subscription's price ID | Fully paid and current.                                                                       |
        | ``trialing``         | Derived from the subscription's price ID | A trial grants the selected tier — that is the point of a trial.                              |
        | ``past_due``         | Derived from the subscription's price ID | Grace period: Stripe is still auto-retrying the card; downgrading on the first missed charge punishes a transient decline. |
        | ``canceled``         | ``FREE``                                 | Subscription conclusively ended.                                                              |
        | ``unpaid``           | ``FREE``                                 | Stripe's payment retries are exhausted; no further attempts will be made.                     |
        | ``incomplete_expired`` | ``FREE``                               | The first invoice was never paid within the window — the subscription never actually started. |

        Also persists ``subscription_status`` (the raw Stripe status
        string), ``current_period_end``, and ``cancel_at_period_end`` (Fix
        3) so the dashboard can show real values instead of the previous
        always-``None``/always-``False`` placeholders.

        Event-ordering / idempotency (Fix 6): Stripe does not guarantee
        webhook delivery order across event types for the same subscription
        — a delayed ``.created`` retry can arrive after a later ``.updated``
        for the same subscription id. Replaying the identical event twice is
        already a no-op (this method is a pure overwrite from the event
        payload, deterministic for a given input). To stop a genuinely
        *stale* event from clobbering newer state, this method skips the
        write when the incoming snapshot's ``current_period_end`` is older
        than the value already persisted for this user: Stripe only ever
        moves a subscription's current period forward (renewal, upgrade,
        downgrade), never backward, so an older period end is conclusive
        proof the incoming event predates what is already on file. The
        guard only fires when *both* values are known — a missing period
        end (e.g. a terminal status change with no active period, or the
        very first event for a user with nothing persisted yet) is never
        treated as evidence of staleness.

        Args:
            subscription: The raw Stripe ``Subscription`` event payload.
            user_repo: Database-backed ``UserRepository`` for this request.
        """
        customer_id = subscription.get("customer")
        status = subscription.get("status")
        subscription_id = subscription.get("id")

        if not customer_id:
            logger.warning(
                "customer.subscription.created/updated event missing "
                "customer id (subscription %s); ignoring",
                subscription_id,
            )
            return

        user = await user_repo.get_by_stripe_customer_id(customer_id)
        if user is None:
            logger.warning(
                "customer.subscription.created/updated for unknown Stripe "
                "customer %s (subscription %s); ignoring",
                customer_id,
                subscription_id,
            )
            return

        period_end_ts = subscription.get("current_period_end")
        current_period_end: Optional[datetime] = (
            datetime.fromtimestamp(period_end_ts, tz=timezone.utc)
            if period_end_ts is not None
            else None
        )
        cancel_at_period_end = bool(subscription.get("cancel_at_period_end", False))

        # Fix 6: reject stale/out-of-order events. See docstring above.
        if (
            current_period_end is not None
            and user.current_period_end is not None
            and current_period_end < user.current_period_end
        ):
            logger.info(
                "Ignoring stale subscription event for customer %s "
                "(subscription %s): incoming current_period_end=%s "
                "precedes already-persisted %s",
                customer_id,
                subscription_id,
                current_period_end,
                user.current_period_end,
            )
            return

        update_fields: dict[str, Any] = {
            "stripe_subscription_id": subscription_id,
            "subscription_status": status,
            "current_period_end": current_period_end,
            "cancel_at_period_end": cancel_at_period_end,
        }

        if status in self._ENTITLED_STATUSES:
            tier = self._resolve_tier_from_subscription(subscription)
            if tier is None:
                logger.warning(
                    "customer.subscription.updated (status=%s) for customer "
                    "%s has no recognized Stripe price id; tier left "
                    "unchanged (currently %s)",
                    status,
                    customer_id,
                    user.tier,
                )
            else:
                update_fields["tier"] = tier.value
        elif status in self._TERMINATED_STATUSES:
            update_fields["tier"] = BillingTier.FREE.value
        else:
            logger.info(
                "customer.subscription.updated status=%s for customer %s is "
                "a transient/unhandled state; tier left unchanged",
                status,
                customer_id,
            )

        await user_repo.update(user.user_id, **update_fields)
        logger.info(
            "Persisted subscription update for user %s: status=%s tier=%s",
            user.user_id,
            status,
            update_fields.get("tier", user.tier),
        )

    async def _handle_subscription_deleted_db(
        self,
        subscription: dict[str, Any],
        user_repo: "UserRepository",
    ) -> None:
        """Downgrade user to free tier when subscription is cancelled (DB-backed).

        Also clears the Fix 3 subscription fields (``subscription_status``
        set to ``"canceled"``, ``current_period_end``/
        ``cancel_at_period_end`` reset) — once the subscription object is
        deleted there is no period to report, and leaving stale values
        behind would misrepresent the account as still having one.
        """
        customer_id = subscription.get("customer")
        if customer_id:
            user = await user_repo.get_by_stripe_customer_id(customer_id)
            if user:
                await user_repo.update(
                    user.user_id,
                    tier=BillingTier.FREE.value,
                    stripe_subscription_id=None,
                    subscription_status="canceled",
                    current_period_end=None,
                    cancel_at_period_end=False,
                )
                logger.info(
                    "Downgraded user %s to free tier", user.user_id
                )

    async def create_portal_session_with_repo(
        self,
        user_id: str,
        return_url: str,
        user_repo: "UserRepository",
    ) -> dict[str, str]:
        """Create a Stripe billing-portal session for a subscribed user.

        Lets a user manage an existing subscription (update payment method,
        change plan, cancel) via Stripe-hosted UI, without exposing any
        billing logic on our side.

        Args:
            user_id: The user requesting portal access.
            return_url: URL Stripe redirects to when the portal session ends.
            user_repo: Database-backed ``UserRepository`` for this request.

        Returns:
            Dict with ``portal_url``.

        Raises:
            ValueError: If Stripe is not configured, the user is not found,
                or the user has no Stripe customer yet (never checked out —
                there is nothing to manage in the portal).
        """
        if not settings.stripe_secret_key:
            raise ValueError(
                "Stripe is not configured. Set PARSIFY_STRIPE_SECRET_KEY."
            )

        stripe = self._get_stripe()

        user = await user_repo.get_by_user_id(user_id)
        if user is None:
            raise ValueError(f"User not found: {user_id}")
        if not user.stripe_customer_id:
            raise ValueError(
                "No billing account found for this user. Start a checkout first."
            )

        # Fix 1: this call was not in the audit's explicit line list (it's
        # part of the just-added dashboard portal endpoint) but is the same
        # blocking-network-call-in-`async def` bug — fixed for the same
        # reason and with the same evidence as the calls above.
        session = await stripe.billing_portal.Session.create_async(
            customer=user.stripe_customer_id,
            return_url=return_url,
        )

        logger.info("Created Stripe billing portal session for user %s", user_id)
        return {"portal_url": session.url}

    async def get_subscription_status_async(
        self,
        user_id: str,
        user_repo: "UserRepository",
    ) -> dict[str, Any]:
        """Get subscription status using a DB-backed user repository.

        Args:
            user_id: Public user identifier.
            user_repo: Database-backed ``UserRepository`` for this request.

        Returns:
            Dict with subscription details.

        Raises:
            ValueError: If user not found.
        """
        user = await user_repo.get_by_user_id(user_id)
        if user is None:
            raise ValueError(f"User not found: {user_id}")

        return {
            "user_id": user_id,
            "tier": user.tier,
            "stripe_subscription_id": user.stripe_subscription_id,
            "is_active": (
                user.tier != BillingTier.FREE.value
                or user.stripe_subscription_id is None
            ),
        }


# Singleton instance
billing_service = BillingService()
