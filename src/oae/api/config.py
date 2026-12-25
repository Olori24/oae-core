import json
import os
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    app_env: str = "development"
    database_url: str = ""
    worker_database_url: str = ""
    # Pepper for HMAC-SHA256 API-key hashing; set in production.
    api_key_pepper: str = ""
    api_control_rate_limit_per_minute: int = 600
    cors_origins: Annotated[list[str], NoDecode] = ["*"]
    allowed_hosts: Annotated[list[str], NoDecode] = ["*"]
    max_job_seconds: int = 300
    sentry_dsn: str = ""
    workspace_root: str = "./data/oae-workspaces"
    workspace_retention_days: int = 30
    workspace_quota_bytes: int = 1024 * 1024 * 1024
    workspace_quota_count: int = 20
    workspace_file_max_bytes: int = 100 * 1024 * 1024
    database_pool_min_size: int = 2
    database_pool_max_size: int = 10
    durable_jobs_enabled: bool = False
    # Apply pending PostgreSQL migrations when the background service
    # starts (advisory-locked, idempotent, schema-owner DATABASE_URL).
    # Set AUTO_MIGRATE_ENABLED=false only when migrations are applied
    # separately (oae-migrate) before the worker/relay start.
    auto_migrate_enabled: bool = True
    worker_authorization_enforcement_enabled: bool = False
    durable_job_lease_seconds: int = 60
    durable_job_max_attempts: int = 3
    durable_job_retry_max_seconds: int = 300
    realtime_events_enabled: bool = False
    outbox_relay_lease_seconds: int = 30
    outbox_relay_batch_size: int = 50
    outbox_relay_retry_max_seconds: int = 300
    sse_poll_seconds: float = 1.0
    sse_heartbeat_seconds: int = 15
    sse_max_connection_seconds: int = 300
    sse_replay_limit: int = 200
    open_weight_model_enabled: bool = False
    open_weight_model_endpoint: str = ""
    open_weight_model_allowed_models: Annotated[list[str], NoDecode] = []
    open_weight_model_timeout_seconds: int = 30
    open_weight_model_max_prompt_chars: int = 12_000
    open_weight_model_max_output_tokens: int = 1_024
    open_weight_model_max_response_chars: int = 16_000
    coding_brain_model: str = ""
    # Canonical public origin (scheme + host, no path), e.g.
    # https://oae.nsos.top. Used for MCP OAuth protected-resource metadata
    # and the WWW-Authenticate challenge, where the resource identifier
    # must be stable and must not depend on a spoofable Host header or a
    # TLS-terminating proxy. Empty = derive from the request (dev only).
    public_base_url: str = ""
    # Operator email for magic-link sign-in (Resend). Empty = honest 503.
    resend_api_key: str = ""
    auth_email_from: str = ""
    # Platform-owner /admin allowlist (comma-separated verified emails).
    # Empty = CEO defaults in platform_admin.py.
    platform_owner_emails: str = ""
    # Optional Origin allowlist for POST /mcp (MCP_ALLOWED_ORIGINS).
    # Empty = any Origin may present a bearer key (remote MCP clients are
    # server-side and send varying/no Origin; there is no cookie/ambient
    # auth to abuse). Set it to lock browser-origin callers down.
    mcp_allowed_origins: Annotated[list[str], NoDecode] = []

    @field_validator("app_env", "database_url", "api_key_pepper", mode="before")
    @classmethod
    def empty_string_to_default(cls, value, info):
        if value == "":
            defaults = {
                "app_env": "development",
                "database_url": "",
                "api_key_pepper": "",
            }
            return defaults[info.field_name]
        return value

    @field_validator(
        "max_job_seconds",
        "api_control_rate_limit_per_minute",
        "durable_job_lease_seconds",
        "durable_job_max_attempts",
        "durable_job_retry_max_seconds",
        "outbox_relay_lease_seconds",
        "outbox_relay_batch_size",
        "outbox_relay_retry_max_seconds",
        "sse_heartbeat_seconds",
        "sse_max_connection_seconds",
        "sse_replay_limit",
        "open_weight_model_timeout_seconds",
        "open_weight_model_max_prompt_chars",
        "open_weight_model_max_output_tokens",
        "open_weight_model_max_response_chars",
        mode="before",
    )
    @classmethod
    def parse_job_seconds(cls, value, info):
        if value is None or value == "":
            defaults = {
                "max_job_seconds": 300,
                "api_control_rate_limit_per_minute": 600,
                "durable_job_lease_seconds": 60,
                "durable_job_max_attempts": 3,
                "durable_job_retry_max_seconds": 300,
                "outbox_relay_lease_seconds": 30,
                "outbox_relay_batch_size": 50,
                "outbox_relay_retry_max_seconds": 300,
                "sse_heartbeat_seconds": 15,
                "sse_max_connection_seconds": 300,
                "sse_replay_limit": 200,
                "open_weight_model_timeout_seconds": 30,
                "open_weight_model_max_prompt_chars": 12_000,
                "open_weight_model_max_output_tokens": 1_024,
                "open_weight_model_max_response_chars": 16_000,
            }
            return defaults[info.field_name]
        return value

    @field_validator("cors_origins", "allowed_hosts", "open_weight_model_allowed_models", "mcp_allowed_origins", mode="before")
    @classmethod
    def parse_list_setting(cls, value, info):
        default = [] if info.field_name in {"open_weight_model_allowed_models", "mcp_allowed_origins"} else ["*"]
        if value is None:
            return default
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return default
            if value.startswith("["):
                try:
                    parsed = json.loads(value)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in value.strip("[]").split(",") if item.strip()]
        raise TypeError("Expected a list or string")

    @field_validator("app_env", mode="after")
    @classmethod
    def normalize_app_env(cls, value: str) -> str:
        # "Production"/" production " must not bypass the production checks.
        return value.strip().lower() or "development"

    @field_validator("public_base_url", mode="after")
    @classmethod
    def check_public_base_url(cls, value: str) -> str:
        raw = (value or "").strip().rstrip("/")
        if not raw:
            return ""
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("PUBLIC_BASE_URL must be an http(s) origin")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("PUBLIC_BASE_URL must not contain credentials, query, or fragment")
        if parsed.path not in {"", "/"}:
            raise ValueError("PUBLIC_BASE_URL must be an origin without a path")
        if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("PUBLIC_BASE_URL must use HTTPS unless it points at localhost")
        return raw

    @field_validator(
        "max_job_seconds",
        "durable_job_lease_seconds",
        "durable_job_max_attempts",
        "durable_job_retry_max_seconds",
        "outbox_relay_lease_seconds",
        "outbox_relay_batch_size",
        "outbox_relay_retry_max_seconds",
        "sse_heartbeat_seconds",
        "sse_max_connection_seconds",
        "sse_replay_limit",
        "workspace_retention_days",
        "workspace_quota_bytes",
        "workspace_quota_count",
        "workspace_file_max_bytes",
        "database_pool_min_size",
        "database_pool_max_size",
        "open_weight_model_timeout_seconds",
        "open_weight_model_max_prompt_chars",
        "open_weight_model_max_output_tokens",
        "open_weight_model_max_response_chars",
        mode="after",
    )
    @classmethod
    def require_positive(cls, value: int, info) -> int:
        if value < 1:
            raise ValueError(f"{info.field_name} must be positive")
        return value

    @field_validator("api_control_rate_limit_per_minute", mode="after")
    @classmethod
    def require_non_negative_rate_limit(cls, value: int) -> int:
        # 0 intentionally disables the limiter; negative is a config error.
        if value < 0:
            raise ValueError("api_control_rate_limit_per_minute must not be negative")
        return value

    @field_validator("sse_poll_seconds", mode="after")
    @classmethod
    def require_positive_poll(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("sse_poll_seconds must be positive")
        return value

    @model_validator(mode="after")
    def validate_production_security(self):
        if self.database_pool_max_size < self.database_pool_min_size:
            raise ValueError("database_pool_max_size must be >= database_pool_min_size")
        if self.app_env == "production":
            if not self.cors_origins or "*" in self.cors_origins:
                raise ValueError("Production requires explicit CORS_ORIGINS; wildcard CORS is forbidden.")
            if not self.allowed_hosts or "*" in self.allowed_hosts:
                raise ValueError("Production requires explicit ALLOWED_HOSTS; wildcard hosts are forbidden.")
            if self.durable_jobs_enabled:
                worker_url = self.resolved_worker_database_url
                api_url = self.resolved_database_url
                if not worker_url:
                    raise ValueError("Production durable jobs require OAE_WORKER_DATABASE_URL.")
                if worker_url == api_url:
                    raise ValueError("Production API and worker database URLs must use separate roles.")
        return self

    @property
    def resolved_database_url(self) -> str:
        """Resolve a branch-isolated preview database before normal environment URLs."""
        if os.getenv("VERCEL_ENV", "").strip().lower() == "preview":
            preview_url = os.getenv("OAE_PREVIEW_DATABASE_URL", "").strip()
            if preview_url:
                return preview_url

        if self.database_url:
            return self.database_url

        for name in (
            "OAE_DB_DATABASE_URL",
            "OAE_DB_URL",
            "OAE_DB_POSTGRES_URL",
            "OAE_DB",
            "OAE_DB_URL_NON_POOLING",
            "POSTGRES_URL",
            "POSTGRES_PRISMA_URL",
            "POSTGRES_URL_NON_POOLING",
        ):
            value = os.getenv(name, "").strip()
            if value:
                return value

        if self.app_env == "production" or os.getenv("VERCEL"):
            return ""
        return "sqlite:///./oae.db"

    @property
    def resolved_worker_database_url(self) -> str:
        if self.worker_database_url:
            return self.worker_database_url
        return os.getenv("OAE_WORKER_DATABASE_URL", "").strip()

    @property
    def database_backend(self) -> str:
        # Worker/relay-only services may set only OAE_WORKER_DATABASE_URL;
        # backend detection must not require the API DATABASE_URL there.
        url = (self.resolved_database_url or self.resolved_worker_database_url).lower()
        if url.startswith(("postgres://", "postgresql://")):
            return "postgres"
        if url.startswith("sqlite:///"):
            return "sqlite"
        return "unknown"

    @property
    def sqlite_path(self) -> Path:
        configured = self.resolved_database_url.removeprefix("sqlite:///")
        return Path(configured)


settings = Settings()
