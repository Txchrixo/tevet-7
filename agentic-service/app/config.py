"""Application configuration via pydantic-settings.

All environment variables are read through this module - never call
``os.getenv`` directly elsewhere. This gives us:

- A single source of truth (this file ↔ ``.env.example``).
- Type validation (e.g. ``TOKEN_QUOTA_PER_TENANT_PER_DAY`` is an int).
- Easy overriding in tests via ``get_settings.cache_clear()`` + env injection.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strongly-typed settings for Tevet-7.

    Every field here has a matching entry in ``.env.example``. Keep them
    in sync when adding new variables.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",  # tolerate unknown env vars (e.g. PATH injected by IDEs)
    )

    # ── Database ─────────────────────────────────────────────────────────────
    # Phase 1 uses an in-process SQLite database (no Postgres needed) so the
    # service runs without external infrastructure. The URL points to a file
    # `dev.db` in the working directory; `init_db()` (see app/db_seed.py)
    # creates and seeds it on startup.
    #
    # NOTE: a sibling Next.js project may export a `DATABASE_URL` env var of
    # its own (e.g. `file:/path/to/custom.db`). The model_validator below
    # ignores any value that is not a valid SQLAlchemy URL so the SQLite
    # default takes over.
    database_url: str = Field(
        default="sqlite+aiosqlite:///./dev.db",
        description="Async SQLAlchemy URL for the tenant business database (SQLite in Phase 1).",
    )

    @field_validator("database_url", mode="after")
    @classmethod
    def _coerce_sqlite_default(cls, v: str) -> str:
        """If DATABASE_URL is not a valid SQLAlchemy URL (e.g. the Next.js
        project's ``file:/...``), fall back to the in-process SQLite default.
        """
        if not v or not any(
            v.startswith(scheme)
            for scheme in (
                "sqlite+aiosqlite:///",
                "sqlite:///",
                "postgresql+asyncpg://",
                "postgresql://",
                "mysql+aiomysql://",
            )
        ):
            return "sqlite+aiosqlite:///./dev.db"
        return v

    # ── LLM ──────────────────────────────────────────────────────────────────
    # Multi-provider: the ModelRouter builds a fallback chain from whichever
    # keys are present, in priority order: Groq → DeepSeek → OpenRouter → Gemini.
    # Each provider has its own base_url + key + model.

    # Groq - primary (14,400 req/day free, function calling, fast).
    groq_api_key: str = Field(default="", description="Groq API key (console.groq.com).")
    groq_model: str = Field(default="llama-3.3-70b-versatile", description="Groq model.")

    # DeepSeek direct - backup (paid but cheap, high quality).
    deepseek_api_key: str = Field(default="", description="DeepSeek direct API key.")
    deepseek_base_url: str = Field(default="https://api.deepseek.com/v1", description="DeepSeek API base URL.")
    deepseek_model: str = Field(default="deepseek-chat", description="DeepSeek model name.")

    # OpenRouter - tertiary (free models via :free suffix).
    openai_api_key: str = Field(default="sk-replace-me", description="OpenRouter API key.")
    llm_base_url: str = Field(
        default="https://openrouter.ai/api/v1",
        description="OpenRouter base URL (used when openai_api_key is set).",
    )
    llm_fallback_models: str = Field(
        default="meta-llama/llama-3.3-70b-instruct:free",
        description="Comma-separated free OpenRouter models for the tertiary tier.",
    )

    # Gemini - last resort (Google AI Studio free tier).
    gemini_api_key: str = Field(default="", description="Google AI Studio Gemini API key.")
    gemini_base_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta/openai/",
        description="Gemini OpenAI-compatible base URL.",
    )
    gemini_model: str = Field(default="gemini-2.0-flash-001", description="Gemini model name.")

    # LLM cache TTL (seconds).
    llm_cache_ttl_seconds: int = Field(default=3600, description="LLM response cache TTL in seconds (default 1h).")

    # Legacy (kept for backward compat - the router uses groq_model/deepseek_model/etc).
    llm_model: str = Field(default="gpt-4o-mini", description="DEPRECATED - kept for backward compat.")
    embedding_model: str = Field(
        default="text-embedding-3-small", description="Default embedding model for RAG."
    )

    # ── Langfuse ─────────────────────────────────────────────────────────────
    # Tracer backend. When BOTH ``langfuse_public_key`` and
    # ``langfuse_secret_key`` are set to non-placeholder values, the tracing
    # factory returns a ``LangfuseTracer`` (ships events to Langfuse in
    # addition to the local SQLite ``traces`` table). When either is None /
    # the placeholder, the factory falls back to ``LocalTracer`` only -
    # this is the dev-mode default. See ``app/tracing/factory.py``.
    langfuse_public_key: str | None = Field(
        default=None,
        description="Langfuse public key. None = use LocalTracer only.",
    )
    langfuse_secret_key: str | None = Field(
        default=None,
        description="Langfuse secret key. None = use LocalTracer only.",
    )
    langfuse_host: str | None = Field(
        default=None,
        description=(
            "Langfuse host URL. None = Langfuse Cloud "
            "(https://cloud.langfuse.com). Set to a self-hosted URL in "
            "production if you run your own Langfuse instance."
        ),
    )

    # ── Drive Producteur connector (dev fallback) ────────────────────────────
    dp_api_base_url: str = Field(default="https://api.drive-producteur.example.com/v1")
    dp_api_token: str = Field(default="replace-me")

    # ── Auth ─────────────────────────────────────────────────────────────────
    jwt_secret: str = Field(default="replace-me-with-openssl-rand-base64-32")
    jwt_algorithm: str = Field(default="HS256")

    # ── Demo reset cron (Phase 6c) ────────────────────────────────────────────
    demo_reset_enabled: bool = Field(
        default=True,
        description="Enable the demo tenant reset cron (every 24h).",
    )
    demo_reset_interval_seconds: int = Field(
        default=86400,
        description="Demo reset interval in seconds (default 24h).",
    )

    # ── Quotas ───────────────────────────────────────────────────────────────
    token_quota_per_tenant_per_day: int = Field(
        default=200_000,
        description="Hard cap on tokens consumed per tenant per UTC day.",
    )

    # ── Feature flags (kill switches) ────────────────────────────────────────
    # All three features shipped and are covered by the eval + e2e suites,
    # so they default ON. The flags remain as operational kill switches:
    # flipping one to false returns 503 on the feature's endpoints without
    # a redeploy.
    enable_rag: bool = Field(default=True)
    enable_human_in_the_loop: bool = Field(default=True)
    enable_multi_tenant_onboarding: bool = Field(default=True)

    # Demo tenant seeding (marie/pierre/admin + Drive Producteur data).
    # Defaults ON in development, but ``validate_production_settings``
    # requires it OFF in production - demo credentials are public in the
    # README and must never exist on a production deployment.
    enable_demo_seed: bool = Field(
        default=True,
        description="Seed the demo tenant + demo accounts on startup.",
    )

    # Legacy "identity in the request body" path (identity_id / role /
    # producer_id in the JSON body, ``admin=true`` query param). It lets
    # ANY caller claim to be admin, so it is OFF by default and refused at
    # boot in production. Turn it on only on a local machine to run the
    # eval harness (``ALLOW_LEGACY_BODY_IDENTITY=true``).
    allow_legacy_body_identity: bool = Field(
        default=False,
        description="Accept caller identity from the request body (eval only, never in production).",
    )

    # Time budget for one agent-generated SQL query. Past it the query is
    # aborted at the database level (see app/connectors/query_guard.py).
    sql_timeout_seconds: float = Field(default=10.0, gt=0)

    # ── Runtime ──────────────────────────────────────────────────────────────
    env: Literal["development", "staging", "production"] = Field(default="development")
    log_level: str = Field(default="INFO")
    cors_origins: str = Field(
        default="*",
        description="Comma-separated list of allowed origins, or '*' for all.",
    )

    # ── Production guards ────────────────────────────────────────────────────
    def validate_production_settings(self) -> list[str]:
        """Return the list of fatal misconfigurations for this environment.

        Called at startup: a non-empty list aborts the boot. Fail-fast is
        the only safe behavior - a deployment with the default JWT secret
        or wide-open CORS is a compromised deployment, not a degraded one.

        - ``development``: no checks.
        - ``staging`` (e.g. a public demo): anything internet-facing must
          still be safe - a real JWT secret, no body identity. Demo
          accounts and permissive CORS are allowed.
        - ``production``: all checks.
        """
        if self.env == "development":
            return []
        errors: list[str] = []
        if self.jwt_secret == "replace-me-with-openssl-rand-base64-32":
            errors.append(
                "JWT_SECRET is the default placeholder - generate one with "
                "`openssl rand -base64 32`."
            )
        elif len(self.jwt_secret) < 32:
            errors.append("JWT_SECRET is shorter than 32 characters.")
        if self.allow_legacy_body_identity:
            errors.append(
                "ALLOW_LEGACY_BODY_IDENTITY is true - any caller could claim "
                "the admin role from the request body."
            )
        if self.env != "production":
            return errors
        if self.cors_origins.strip() == "*":
            errors.append(
                "CORS_ORIGINS is '*' - set it to the frontend origin(s) "
                "in production."
            )
        if self.enable_demo_seed:
            errors.append(
                "ENABLE_DEMO_SEED is true - demo accounts (public "
                "credentials) must not be seeded in production."
            )
        return errors


@lru_cache
def get_settings() -> Settings:
    """Return a cached ``Settings`` instance.

    Cached because pydantic-settings re-reads the env file on every
    instantiation - we don't want that on every request. Tests can reset the
    cache with ``get_settings.cache_clear()``.
    """
    return Settings()
