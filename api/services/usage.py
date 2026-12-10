"""Usage tracking and overage service (#25, #29, #30).

Records API usage and enforces tier-based hourly rate limits.

Fix 3 (scale): the counter used for blocking decisions
(``check_rate_limit``/``check_overage``, via ``get_hourly_count``) is now
backed by Redis (``settings.redis_url``) so the count is correct across
multiple ``uvicorn --workers N`` processes / replicas, not just within one.
Redis is a hard dependency already (ADR-005; also required for ARQ) and the
application refuses to *start* without it reachable (see
``api.app._verify_redis_reachable_or_fail``, checked once at boot). If Redis
becomes unreachable *after* a successful boot, this service does not crash
requests and does not silently pretend nothing happened: every fallback is
logged at ERROR (rate-limited to avoid log floods) and counted via
``redis_degraded_hits`` / ``last_redis_error`` so it is observable (e.g. from
a future health check or metrics scrape), before falling back to an
in-process counter for that single degraded request. See the accompanying
fix report ("Fix 3") for the fail-loud-at-boot vs. logged-degradation-at-
runtime tradeoff and why both are used together.

The historical in-memory ``_records``/``_daily_counts`` structures still back
the analytics reads (``get_summary``, ``get_daily_breakdown``) unchanged.
Migrating those to Postgres (``UsageRepository``) would require an async
rewrite of their callers in ``api/routers/usage.py`` and
``api/routers/dashboard/usage.py`` — both outside this fix's ownership
boundary (see "OFFENE RISIKEN" in the fix report) — so it is tracked as a
follow-up rather than attempted here.

Fix 2 (identity): callers now pass the resolved **billing identity** to
``record``/``check_rate_limit``/``check_overage`` — for the API-key surface
this is ``APIKey.user_id`` (not the key's own ``key_id``), and for the
Clerk-authenticated dashboard surface it is ``User.user_id``. Both surfaces
resolve to the same ``User`` (ADR-008), so a user's quota is now shared
across every API key they own and the dashboard, closing the gap where
dashboard-originated requests (e.g. ``POST /dashboard/scrape``) were neither
rate-limited nor counted at all. The parameter is still named ``key_id`` for
backward compatibility with existing callers/tests that pass an opaque
bucket identifier — despite the name, it no longer has to be a literal API
key. ``api.middleware.usage.UsageTrackingMiddleware`` additionally
dual-writes under the API key's own ``key_id`` (when one exists) so the
existing per-key analytics readers (outside this fix's ownership) keep
working unchanged; see that module's docstring.

Read-path parity follow-up (2026-07): the dual-write above originally
existed because BOTH ``api/routers/usage.py`` and
``api/routers/dashboard/usage.py`` read per-key summaries. That is no
longer true for the dashboard router — it has been migrated to read the
shared ``user_id`` bucket directly
(``get_summary(user.user_id, ...)``/``get_daily_breakdown(user.user_id,
...)``), matching the identity enforcement actually checks; see that
module's docstring for the two user-facing bugs (an all-zero summary for
keyless dashboard users, and an inflated displayed limit for users with
active keys) this closes. The dual-write in ``UsageTrackingMiddleware``
must still be kept regardless: ``api/routers/usage.py`` (the
API-key-authenticated surface, unchanged, outside this follow-up's
ownership boundary) still reads by each individual key's own ``key_id``
and is now the sole surviving consumer of that per-key bucket.

Fix 4 (pages_scraped was structurally always zero): ``pages_scraped`` in
``get_summary``/``get_daily_breakdown`` was always ``0`` because ``record()``
is only ever called from ``UsageTrackingMiddleware`` at HTTP-request time,
before any page has been scraped — the count is only known once
``api.workers.scrape_worker.run_scrape_job`` finishes. ``record_job_pages()``
lets the worker attribute a completed job's page count to the owning user
without touching the request-counting state ``record()`` also updates (see
that method's docstring for why a second call to ``record()`` itself would
have double-counted the job as two requests).
"""

import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional, cast

from ..models.schemas import BillingTier

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids a hard import
    import redis as redis_module

logger = logging.getLogger(__name__)

# Tier limits — centralised definition (#26)
TIER_LIMITS: dict[BillingTier, dict[str, int]] = {
    BillingTier.FREE: {
        "requests_per_hour": 100,
        "max_pages_per_request": 100,
        "max_concurrent_jobs": 2,
        "price_monthly_cents": 0,
    },
    BillingTier.PRO: {
        "requests_per_hour": 1000,
        "max_pages_per_request": 5000,
        "max_concurrent_jobs": 10,
        "price_monthly_cents": 4900,
    },
    BillingTier.ENTERPRISE: {
        "requests_per_hour": 10000,
        "max_pages_per_request": 10000,
        "max_concurrent_jobs": 50,
        "price_monthly_cents": 29900,
    },
}

#: Redis key namespace for the distributed hourly counters.
_REDIS_KEY_PREFIX = "parsify:usage:hourly"
#: TTL applied to a fresh hourly bucket — a little over an hour so a bucket
#: created near the top of the hour still covers the full window.
_REDIS_BUCKET_TTL_SECONDS = 3700
#: Minimum interval between repeated "Redis degraded" log lines, so a long
#: outage logs once per window rather than once per request (still counted
#: via ``redis_degraded_hits`` regardless of whether it was logged).
_DEGRADED_LOG_THROTTLE_SECONDS = 5.0


@dataclass
class UsageEntry:
    """Single API usage record."""

    timestamp: datetime
    endpoint: str
    method: str
    status_code: int
    response_time_ms: float
    key_id: Optional[str] = None
    pages_count: int = 0


def _hour_bucket(now: datetime) -> str:
    """Return the calendar-hour bucket suffix for *now* (UTC)."""
    return now.strftime("%Y-%m-%d-%H")


class UsageService:
    """Tracks API usage and enforces tier limits.

    Args:
        redis_client: Explicit Redis client to use for the distributed
            hourly counter (e.g. a ``fakeredis.FakeRedis()`` instance in
            tests). When omitted, a real ``redis.Redis`` client is
            constructed lazily from ``settings.redis_url`` on first use —
            construction itself never fails (the client is lazy/pooled), so
            a broken/unreachable Redis is only ever discovered, and logged,
            at the point of an actual command.
        redis_url: Overrides ``settings.redis_url`` for the lazily
            constructed client. Ignored when *redis_client* is given.
    """

    def __init__(
        self,
        redis_client: Optional["redis_module.Redis"] = None,
        redis_url: Optional[str] = None,
    ) -> None:
        self._records: list[UsageEntry] = []
        self._hourly_counts: dict[str, int] = defaultdict(int)  # "key_id:hour" -> count
        self._daily_counts: dict[str, dict[str, int]] = defaultdict(
            lambda: {"requests": 0, "pages": 0, "errors": 0}
        )

        self._redis_client = redis_client
        self._redis_client_attempted = redis_client is not None
        self._redis_url = redis_url

        #: Observability for the "explicit degradation, never silent" design
        #: (Fix 3) — incremented on every Redis failure, independent of the
        #: log throttle below.
        self.redis_degraded_hits = 0
        self.last_redis_error: Optional[str] = None
        self._last_degraded_log_at: Optional[float] = None

    # -- Redis client plumbing -------------------------------------------------

    def _get_client(self) -> Optional["redis_module.Redis"]:
        """Return the configured Redis client, constructing it lazily once.

        Returns:
            The Redis client, or ``None`` if one could not be constructed at
            all (e.g. the ``redis`` package is unavailable) — a distinct,
            logged condition from "constructed but unreachable at command
            time", which is handled per-call in ``_redis_get``/``_redis_incr``.
        """
        if self._redis_client is not None or self._redis_client_attempted:
            return self._redis_client

        self._redis_client_attempted = True
        try:
            import redis  # local import: mirrors api/routers/health.py's

            self._redis_client = redis.Redis.from_url(
                self._redis_url or _settings_redis_url(),
                socket_connect_timeout=1,
                socket_timeout=1,
            )
        except Exception as exc:  # pragma: no cover - misconfigured URL/import
            logger.error("Could not construct the Redis client for usage tracking: %s", exc)
            self._redis_client = None
        return self._redis_client

    def _mark_degraded(self, operation: str, identity: str, exc: Exception) -> None:
        """Record and (rate-limited) log a Redis failure. Never silent."""
        self.redis_degraded_hits += 1
        self.last_redis_error = f"{operation}: {exc}"

        now = time.monotonic()
        should_log = (
            self._last_degraded_log_at is None
            or now - self._last_degraded_log_at > _DEGRADED_LOG_THROTTLE_SECONDS
        )
        if should_log:
            self._last_degraded_log_at = now
            logger.error(
                "Usage/rate-limit Redis backend unreachable during %s "
                "(identity=%s): %s -- falling back to an in-process counter "
                "for this request. This is an explicitly logged degradation "
                "(Fix 3 / fail-loud.md), NOT a silent switch: counts are "
                "unreliable across multiple worker processes/replicas while "
                "this persists. redis_degraded_hits=%d",
                operation,
                identity,
                exc,
                self.redis_degraded_hits,
            )

    def _redis_key(self, identity: str, now: datetime) -> str:
        return f"{_REDIS_KEY_PREFIX}:{identity}:{_hour_bucket(now)}"

    def _redis_incr(self, identity: str, now: datetime) -> None:
        """Increment the distributed hourly counter for *identity*.

        On any Redis error, logs (throttled) and returns without raising —
        the legacy in-process ``_hourly_counts`` increment (done by the
        caller, unconditionally) is what backs enforcement for this single
        request instead.
        """
        client = self._get_client()
        if client is None:
            return
        try:
            from redis.exceptions import RedisError

            pipe = client.pipeline()
            pipe.incr(self._redis_key(identity, now))
            pipe.expire(self._redis_key(identity, now), _REDIS_BUCKET_TTL_SECONDS)
            pipe.execute()
        except RedisError as exc:
            self._mark_degraded("write", identity, exc)
        except Exception as exc:  # pragma: no cover - defensive: never silent
            self._mark_degraded("write", identity, exc)

    def _redis_get(self, identity: str, now: datetime) -> Optional[int]:
        """Return the distributed hourly count for *identity*, or ``None``.

        ``None`` means "Redis unavailable, use the in-process fallback" —
        distinct from a genuine ``0`` count.
        """
        client = self._get_client()
        if client is None:
            return None
        try:
            from redis.exceptions import RedisError

            # Sync client: get() returns bytes/str/None, not an Awaitable.
            raw = cast("bytes | str | None", client.get(self._redis_key(identity, now)))
            return int(raw) if raw is not None else 0
        except RedisError as exc:
            self._mark_degraded("read", identity, exc)
            return None
        except Exception as exc:  # pragma: no cover - defensive: never silent
            self._mark_degraded("read", identity, exc)
            return None

    # -- Public API (signatures unchanged for backward compatibility) --------

    def record(
        self,
        endpoint: str,
        method: str,
        status_code: int,
        response_time_ms: float,
        key_id: Optional[str] = None,
        pages_count: int = 0,
    ) -> None:
        """Record a single API usage event.

        Args:
            endpoint: API path that was called.
            method: HTTP method.
            status_code: HTTP response status code.
            response_time_ms: Request processing time in milliseconds.
            key_id: Billing identity this hit is attributed to (see module
                docstring — despite the name, this is the resolved
                ``user_id`` for enforcement purposes; callers may also record
                under a literal API key's ``key_id`` for backward-compatible
                per-key analytics).
            pages_count: Pages consumed by this request.
        """
        now = datetime.now(timezone.utc)
        entry = UsageEntry(
            timestamp=now,
            endpoint=endpoint,
            method=method,
            status_code=status_code,
            response_time_ms=response_time_ms,
            key_id=key_id,
            pages_count=pages_count,
        )
        self._records.append(entry)

        if key_id:
            hour_key = f"{key_id}:{_hour_bucket(now)}"
            self._hourly_counts[hour_key] += 1

            day_key = f"{key_id}:{now.strftime('%Y-%m-%d')}"
            self._daily_counts[day_key]["requests"] += 1
            self._daily_counts[day_key]["pages"] += pages_count
            if status_code >= 400:
                self._daily_counts[day_key]["errors"] += 1

            # Fix 3: also increment the distributed counter. Failures degrade
            # (logged) to the in-process counter above, which was already
            # updated unconditionally.
            self._redis_incr(key_id, now)

    def record_job_pages(
        self,
        user_id: str,
        pages_count: int,
        job_id: str,
        job_status: str = "completed",
    ) -> None:
        """Attribute pages consumed by a finished background job to a user.

        Structural gap this closes (Fix 4): ``record()`` above is only ever
        called from ``api.middleware.usage.UsageTrackingMiddleware``, which
        runs at HTTP-request time — but a scrape job returns its 202
        immediately and the real page count is only known much later, once
        ``api.workers.scrape_worker.run_scrape_job`` finishes. Before this
        method existed, no code path ever passed a non-zero ``pages_count``
        to ``record()``, so ``get_summary``'s ``pages_scraped`` and
        ``get_daily_breakdown``'s ``pages_scraped`` were structurally always
        ``0`` regardless of how much scraping actually happened.

        Deliberately NOT implemented as a call to ``record()``: that method
        also increments the hourly/Redis counters that back
        ``check_rate_limit``/``check_overage``. Those already counted this
        job once, at submission time (the request that returned 202).
        Calling ``record()`` again here would silently double-count a single
        job as two requests against the caller's hourly quota. This method
        only ever touches the page-count-bearing state (``_records``, which
        ``get_summary`` sums, and the daily ``"pages"`` bucket
        ``get_daily_breakdown`` reads) — never ``_hourly_counts`` or Redis.

        What is counted (see the caller in ``api.workers.scrape_worker`` for
        the full rationale): only *successfully scraped* pages of a job that
        reached ``JobStatus.COMPLETED``. Pages that failed to fetch within
        an otherwise-successful job are not billed — the user received no
        content for them. Jobs that end in ``JobStatus.FAILED`` are never
        passed to this method at all: the worker has no reliable
        partial-progress count to report once
        ``ScraperService.start_scrape`` raises (the in-progress scraper
        instance and its partial ``visited_urls`` are local to that method
        and never returned on exception), so guessing a number — including
        a silent ``0`` — would misrepresent an unknown quantity as a known
        one. The worker instead logs that gap explicitly (fail-loud.md)
        rather than calling this method with a fabricated count.

        Args:
            user_id: Resolved ``User.user_id`` — the same billing identity
                ``check_rate_limit``/``check_overage`` enforce against (see
                module docstring's Fix 2), never a raw API key, job id, or
                any other proxy identifier.
            pages_count: Number of successfully scraped pages to attribute.
            job_id: The job this count came from — logged only, not used as
                a key.
            job_status: Informational label for the log line and the
                recorded entry's synthetic endpoint
                (``worker:scrape_job:<job_status>``). Callers should only
                ever pass ``"completed"`` today — see "What is counted"
                above for why failed jobs never reach this method.
        """
        now = datetime.now(timezone.utc)
        entry = UsageEntry(
            timestamp=now,
            endpoint=f"worker:scrape_job:{job_status}",
            method="JOB",
            status_code=200,
            response_time_ms=0.0,
            key_id=user_id,
            pages_count=pages_count,
        )
        self._records.append(entry)

        day_key = f"{user_id}:{now.strftime('%Y-%m-%d')}"
        self._daily_counts[day_key]["pages"] += pages_count

        logger.info(
            "Recorded %d page(s) consumed by user %s from job %s (status=%s)",
            pages_count,
            user_id,
            job_id,
            job_status,
        )

    def get_hourly_count(self, key_id: str) -> int:
        """Get the request count for the current hour.

        Prefers the distributed Redis counter (correct across worker
        processes); falls back to the in-process counter, loudly, if Redis
        is unavailable (see ``_mark_degraded``).
        """
        now = datetime.now(timezone.utc)
        redis_count = self._redis_get(key_id, now)
        if redis_count is not None:
            return redis_count

        hour_key = f"{key_id}:{_hour_bucket(now)}"
        return self._hourly_counts.get(hour_key, 0)

    def seconds_until_reset(self) -> int:
        """Seconds remaining until the current hourly window rolls over.

        Used to populate the ``Retry-After`` header on a 429 response.
        """
        now = datetime.now(timezone.utc)
        next_hour = (now.replace(minute=0, second=0, microsecond=0)) + timedelta(hours=1)
        return max(1, int((next_hour - now).total_seconds()))

    def check_rate_limit(self, key_id: str, tier: BillingTier) -> tuple[bool, int]:
        """Check if a key has exceeded its hourly rate limit.

        Returns:
            Tuple of (is_allowed, remaining_requests).
        """
        limit = TIER_LIMITS[tier]["requests_per_hour"]
        current = self.get_hourly_count(key_id)
        remaining = max(0, limit - current)
        return current < limit, remaining

    def check_overage(self, key_id: str, tier: BillingTier) -> dict[str, object]:
        """Check overage status for a key (#30).

        Soft limits: allow requests up to 120% of tier limit with warnings.
        Hard limit: block at 150% of tier limit.

        Returns:
            Dict with is_over_soft, is_over_hard, usage_percentage, message.
        """
        limit = TIER_LIMITS[tier]["requests_per_hour"]
        current = self.get_hourly_count(key_id)
        percentage = (current / limit * 100) if limit > 0 else 0

        soft_threshold = 120.0
        hard_threshold = 150.0

        result: dict[str, object] = {
            "current_usage": current,
            "limit": limit,
            "usage_percentage": round(percentage, 1),
            "is_over_soft": percentage >= soft_threshold,
            "is_over_hard": percentage >= hard_threshold,
            "message": "Within limits",
        }

        if percentage >= hard_threshold:
            result["message"] = (
                f"Hard limit exceeded ({percentage:.0f}% of {limit}/hr). "
                "Requests are blocked. Upgrade your plan."
            )
        elif percentage >= soft_threshold:
            result["message"] = (
                f"Soft limit warning ({percentage:.0f}% of {limit}/hr). "
                "Consider upgrading your plan."
            )
        elif percentage >= 80:
            result["message"] = (
                f"Approaching limit ({percentage:.0f}% of {limit}/hr)."
            )

        return result

    def get_summary(
        self, key_id: str, tier: BillingTier
    ) -> dict[str, object]:
        """Get usage summary for dashboard (#29)."""
        now = datetime.now(timezone.utc)
        limit = TIER_LIMITS[tier]["requests_per_hour"]
        current = self.get_hourly_count(key_id)

        total_pages = sum(
            r.pages_count for r in self._records if r.key_id == key_id
        )

        return {
            "key_id": key_id,
            "tier": tier.value,
            "period_start": now.replace(minute=0, second=0, microsecond=0).isoformat(),
            "period_end": now.replace(minute=59, second=59, microsecond=999999).isoformat(),
            "total_requests": current,
            "requests_limit": limit,
            "pages_scraped": total_pages,
            "is_over_limit": current >= limit,
            "overage_percentage": round((current / limit * 100) - 100, 1) if current > limit else 0,
        }

    def get_daily_breakdown(
        self, key_id: str, days: int = 30
    ) -> list[dict[str, object]]:
        """Get daily usage breakdown for a key."""
        today = date.today()
        results: list[dict[str, object]] = []
        for i in range(days):
            day_str = (
                datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
                - timedelta(days=i)
            ).strftime("%Y-%m-%d")
            day_key = f"{key_id}:{day_str}"
            stats = self._daily_counts.get(day_key, {"requests": 0, "pages": 0, "errors": 0})
            results.append({
                "date": day_str,
                "request_count": stats["requests"],
                "pages_scraped": stats["pages"],
                "errors": stats["errors"],
            })
        return results


def _settings_redis_url() -> str:
    """Return ``settings.redis_url`` (local import avoids a circular import)."""
    from ..config import settings

    return settings.redis_url


# Singleton instance
usage_service = UsageService()
