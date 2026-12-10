"""Parsify REST API application factory."""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import settings
from .middleware.body_limit import BodySizeLimitMiddleware
from .middleware.logging_config import setup_logging
from .middleware.request_id import RequestIDMiddleware
from .middleware.usage import UsageTrackingMiddleware

logger = logging.getLogger(__name__)


async def _verify_redis_reachable_or_fail() -> None:
    """Fail loud at startup if the Redis rate-limit/usage backend is down.

    Fix 3 (fail-loud.md): rather than silently letting every request run
    with rate limiting effectively disabled whenever Redis is unreachable,
    the application refuses to start serving traffic at all. This mirrors
    ADR-005 ("Redis required, already needed for ARQ") and is checked once
    at boot — not per request. An already-running instance instead degrades
    explicitly and loudly *per request* (see
    ``UsageService._mark_degraded`` in api/services/usage.py) rather than
    crashing mid-traffic on a transient blip: a hard crash after successful
    boot would itself be a worse availability outcome than continuing to
    serve already-paying customers with a logged, observable degradation.

    Raises:
        RuntimeError: If Redis cannot be reached within a short timeout.
    """
    import redis.asyncio as aioredis

    client = aioredis.from_url(
        settings.redis_url, socket_connect_timeout=2, socket_timeout=2
    )
    try:
        await client.ping()
    except Exception as exc:
        raise RuntimeError(
            "Startup aborted: the Redis rate-limiting/usage backend "
            f"({settings.redis_url}) is unreachable ({exc}). Parsify "
            "requires Redis at boot (ADR-005) and refuses to silently start "
            "serving traffic with tier rate limiting disabled."
        ) from exc
    finally:
        await client.aclose()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage application lifecycle: verify Redis, init/dispose the DB engine.

    Args:
        app: The FastAPI application instance.

    Yields:
        Control to the application while it is running.
    """
    from .db.engine import create_async_engine_from_settings, dispose_engine

    await _verify_redis_reachable_or_fail()

    create_async_engine_from_settings()
    logger.info("Database engine initialized")
    yield
    await dispose_engine()
    logger.info("Database engine disposed")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application.

    Registers all routers under /api/v1 and attaches middleware
    for authentication, rate limiting, usage tracking, and request IDs.

    Returns:
        A fully configured FastAPI application instance.
    """
    from .middleware.sentry_config import init_sentry

    init_sentry()
    setup_logging()

    app = FastAPI(
        title="Parsify API",
        description="Documentation scraping and processing REST API",
        version="0.3.0",
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )

    # --- Middleware (order matters: last added = first executed) ---

    # CORS for dashboard frontend
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.dashboard_origin],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Request ID propagation — must be outermost to stamp every response
    app.add_middleware(RequestIDMiddleware)

    # Usage tracking — records every request
    app.add_middleware(UsageTrackingMiddleware)

    # Body size limit (Fix 4) — added last so it executes FIRST, rejecting
    # oversized requests before request ID / CORS / usage-tracking do any
    # work at all, and well before auth DB lookups or Pydantic validation.
    app.add_middleware(BodySizeLimitMiddleware)

    # Rate limiting is enforced per-router via
    # api.middleware.rate_limit.enforce_api_key_rate_limit /
    # enforce_dashboard_rate_limit (see api/routers/{scrape,process,jobs,
    # usage}.py and api/routers/dashboard/__init__.py) — tier-aware and keyed
    # on the verified user identity, not a single global slowapi limiter.

    # --- Routers ---

    from .routers import auth, billing, dashboard, health, jobs, process, scrape, usage

    app.include_router(health.router)
    app.include_router(scrape.router, prefix="/api/v1")
    app.include_router(jobs.router, prefix="/api/v1")
    app.include_router(process.router, prefix="/api/v1")
    app.include_router(auth.router, prefix="/api/v1")
    app.include_router(billing.router, prefix="/api/v1")
    app.include_router(usage.router, prefix="/api/v1")
    app.include_router(dashboard.router, prefix="/api/v1")

    logger.info("Parsify API application created (version 0.3.0)")
    return app


app = create_app()
