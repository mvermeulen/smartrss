"""Application configuration loaded from environment variables."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from smartrss.domain.fts_text import validate_fts_language

_KEEP_ALIVE_RE = re.compile(r"^(?:-1|0|[0-9]+|(?:[0-9]+(?:\.[0-9]+)?(?:ns|us|µs|ms|s|m|h))+)$")


def _split_csv(value: str | list[str]) -> list[str]:
    if isinstance(value, list):
        return [item.strip() for item in value if item.strip()]
    return [item.strip() for item in value.split(",") if item.strip()]


def redact_secret(text: str, secret: str) -> str:
    """Replace any occurrence of a non-empty secret string with [REDACTED] (S3)."""
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


class Settings(BaseSettings):
    """Infrastructure settings validated via Pydantic BaseSettings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    database_url: str = Field(
        default="postgresql+psycopg://smartrss:smartrss@localhost:5432/smartrss",
        alias="DATABASE_URL",
    )
    lan_port: int = Field(default=8080, alias="LAN_PORT", ge=1, le=65535)
    allowed_hosts_raw: str = Field(
        default="localhost,localhost:8080,127.0.0.1,127.0.0.1:8080",
        alias="ALLOWED_HOSTS",
    )
    cors_allow_origins_raw: str = Field(
        default="http://localhost:8080,http://localhost:4180",
        alias="CORS_ALLOW_ORIGINS",
    )
    ssrf_blocked_cidrs_raw: str = Field(default="", alias="SSRF_BLOCKED_CIDRS")

    worker_mode: Literal["daemon", "cron"] = Field(default="daemon", alias="WORKER_MODE")
    worker_io_concurrency: int = Field(default=4, alias="WORKER_IO_CONCURRENCY", ge=1, le=64)
    worker_poll_interval_seconds: int = Field(
        default=30, alias="WORKER_POLL_INTERVAL_SECONDS", ge=1, le=3600
    )

    # Initial seed defaults used only in Alembic migration 0001
    default_poll_interval_minutes: int = Field(
        default=60, alias="DEFAULT_POLL_INTERVAL_MINUTES", ge=5
    )
    default_backfill_cap: int = Field(default=10, alias="DEFAULT_BACKFILL_CAP", ge=0)
    default_expiration_days: int = Field(default=30, alias="DEFAULT_EXPIRATION_DAYS", ge=0)

    # Milestone 1d: Operator-configured host-native LLM endpoint (env-only, NFR-SEC-04)
    llm_runtime: Literal["ollama", "llamacpp"] = Field(default="ollama", alias="LLM_RUNTIME")
    llm_base_url: str = Field(default="", alias="LLM_BASE_URL")
    llm_chat_model: str = Field(
        default="qwen3.5:35b-a3b-q8_0-ctx256k",
        alias="LLM_CHAT_MODEL",
    )
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    llm_num_ctx: int = Field(default=8192, alias="LLM_NUM_CTX", ge=2048, le=65536)
    llm_temperature: float = Field(default=0.1, alias="LLM_TEMPERATURE", ge=0.0, le=2.0)
    llm_max_output_tokens: int = Field(default=1024, alias="LLM_MAX_OUTPUT_TOKENS", ge=256, le=8192)
    llm_timeout_seconds: int = Field(default=180, alias="LLM_TIMEOUT_SECONDS", ge=10, le=600)
    llm_disable_thinking: bool = Field(default=True, alias="LLM_DISABLE_THINKING")
    llm_keep_alive: str = Field(default="5m", alias="LLM_KEEP_ALIVE")
    llm_health_cache_seconds: int = Field(
        default=30, alias="LLM_HEALTH_CACHE_SECONDS", ge=5, le=300
    )

    # Milestone 1e: Operator-configured embedding endpoint (env-only, NFR-SEC-04)
    llm_embed_model: str = Field(default="nomic-embed-text:latest", alias="LLM_EMBED_MODEL")
    llm_embed_runtime: Literal["", "ollama", "llamacpp"] = Field(
        default="", alias="LLM_EMBED_RUNTIME"
    )
    llm_embed_base_url: str = Field(default="", alias="LLM_EMBED_BASE_URL")
    llm_embed_api_key: str = Field(default="", alias="LLM_EMBED_API_KEY")
    llm_embed_timeout_seconds: int = Field(
        default=30, alias="LLM_EMBED_TIMEOUT_SECONDS", ge=5, le=120
    )
    llm_embed_batch_size: int = Field(default=16, alias="LLM_EMBED_BATCH_SIZE", ge=1, le=64)

    synclog_strict_guard: bool = Field(default=False, alias="SYNCLOG_STRICT_GUARD")
    fts_language: str = Field(default="english", alias="FTS_LANGUAGE")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @field_validator("fts_language")
    @classmethod
    def _validate_fts_language(cls, value: str) -> str:
        return validate_fts_language(value)

    @field_validator("cors_allow_origins_raw")
    @classmethod
    def _reject_wildcard_cors(cls, value: str) -> str:
        origins = _split_csv(value)
        if any(origin == "*" for origin in origins):
            raise ValueError("Wildcard '*' is forbidden in CORS_ALLOW_ORIGINS")
        return value

    @field_validator("allowed_hosts_raw")
    @classmethod
    def _reject_wildcard_hosts(cls, value: str) -> str:
        hosts = _split_csv(value)
        if any("*" in host for host in hosts):
            raise ValueError("Wildcards are forbidden in ALLOWED_HOSTS")
        return value

    @field_validator("llm_base_url", "llm_embed_base_url")
    @classmethod
    def _validate_llm_base_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        parsed = urlsplit(cleaned)
        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError("LLM base URL must use http:// or https:// scheme")
        if not parsed.hostname:
            raise ValueError("LLM base URL must include a non-empty host")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("LLM base URL must not embed credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("LLM base URL must not contain a query string or fragment")
        return cleaned.rstrip("/")

    @field_validator("llm_chat_model")
    @classmethod
    def _validate_llm_chat_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 200:
            raise ValueError("LLM_CHAT_MODEL must be 1..200 non-whitespace characters")
        return cleaned

    @field_validator("llm_embed_model")
    @classmethod
    def _validate_llm_embed_model(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) > 200:
            raise ValueError("LLM_EMBED_MODEL must be <= 200 characters")
        return cleaned

    @field_validator("llm_keep_alive")
    @classmethod
    def _validate_llm_keep_alive(cls, value: str) -> str:
        cleaned = str(value).strip()
        if not _KEEP_ALIVE_RE.match(cleaned):
            raise ValueError(
                "LLM_KEEP_ALIVE must be -1, 0, an integer number of seconds, "
                "or an Ollama duration string (e.g. '5m', '30s', '1h30m')"
            )
        return cleaned

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return frozenset(h.lower() for h in _split_csv(self.allowed_hosts_raw))

    @property
    def cors_allow_origins(self) -> list[str]:
        return _split_csv(self.cors_allow_origins_raw)

    @property
    def ssrf_blocked_cidrs(self) -> list[str]:
        return _split_csv(self.ssrf_blocked_cidrs_raw)

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_base_url)

    @property
    def effective_embed_runtime(self) -> Literal["ollama", "llamacpp"]:
        if self.llm_embed_runtime:
            return self.llm_embed_runtime
        return self.llm_runtime

    @property
    def effective_embed_base_url(self) -> str:
        return self.llm_embed_base_url or self.llm_base_url

    @property
    def effective_embed_api_key(self) -> str:
        if self.llm_embed_base_url:
            return self.llm_embed_api_key
        return self.llm_embed_api_key or self.llm_api_key

    @property
    def embed_configured(self) -> bool:
        return bool(self.effective_embed_base_url and self.llm_embed_model)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached process settings."""
    return Settings()
