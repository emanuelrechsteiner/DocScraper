"""Application configuration using Pydantic settings."""

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Parsify API configuration.

    All settings can be overridden via environment variables.
    """

    # App
    app_name: str = "Parsify API"
    debug: bool = False

    # Redis
    redis_url: str = "redis://localhost:6379"

    # Authentication
    api_key_prefix: str = "pk_"

    # Rate limiting — actual per-tier request/hour ceilings live in
    # api.services.usage.TIER_LIMITS (the single source of truth consumed by
    # UsageService.check_rate_limit). The string settings that used to live
    # here (rate_limit_free/pro/enterprise) were dead configuration: they fed
    # a slowapi ``default_limits=[...]`` list that was never actually wired
    # to any middleware or route decorator, so nothing ever read them for
    # enforcement (see api/middleware/rate_limit.py history / Fix 1 report).
    # Removed rather than left in place to avoid misleading future readers
    # into thinking this is the tier-limit configuration surface.

    # Request body size limits (Fix 4 — #hardening). Enforced by
    # api.middleware.body_limit.BodySizeLimitMiddleware before expensive
    # JSON parsing / auth DB lookups run. scrape/process/job payloads are
    # small JSON documents, so the general default is deliberately tight;
    # the Stripe webhook path gets its own, larger override (Stripe payloads
    # for events with many line items can exceed the general default).
    max_request_body_bytes: int = 1_048_576  # 1 MiB
    max_webhook_body_bytes: int = 5_242_880  # 5 MiB

    # Stripe billing
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_free: str = ""
    stripe_price_pro: str = ""
    stripe_price_enterprise: str = ""

    # Database
    database_url: str = "postgresql+asyncpg://parsify:parsify@localhost:5432/parsify"
    database_echo: bool = False

    # Clerk (dashboard auth)
    clerk_jwks_url: str = ""
    clerk_publishable_key: str = ""
    # Expected token issuer (Clerk Frontend API URL, e.g.
    # "https://clerk.your-domain.com"). When set, the `iss` claim is verified.
    clerk_issuer: str = ""
    # Comma-separated allowlist of authorized parties (`azp` claim). Defaults to
    # ``dashboard_origin`` when empty. Tokens whose `azp` is not allowed are rejected.
    clerk_authorized_parties: str = ""

    # Dashboard
    dashboard_origin: str = "http://localhost:5173"

    # Monitoring
    sentry_dsn: str = ""

    # Logging
    log_level: str = "INFO"
    log_format: str = "json"  # "json" or "text"

    # Webhooks
    webhook_timeout: int = 30
    webhook_max_retries: int = 3

    # Job defaults
    max_concurrent_jobs: int = 5
    job_result_ttl: int = 86400  # 24 hours in seconds

    # Process job input sandbox (path-traversal guard). `ProcessRequest.input_dir`
    # is resolved and must stay within this directory — matches the default
    # output directory used by ScraperService, so "process" naturally consumes
    # what a prior "scrape" job produced. Override in production via
    # PARSIFY_PROCESS_INPUT_BASE_DIR.
    process_input_base_dir: str = "scrape_output"

    model_config = {"env_file": ".env", "env_prefix": "PARSIFY_", "extra": "ignore"}


settings = Settings()
