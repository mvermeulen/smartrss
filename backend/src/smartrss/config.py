"""Application configuration loaded from environment variables."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from smartrss.domain.fts_text import validate_fts_language

_KEEP_ALIVE_RE = re.compile(r"^(?:-1|0|[0-9]+|(?:[0-9]+(?:\.[0-9]+)?(?:ns|us|µs|ms|s|m|h))+)$")

ALLOWED_RUN_WINDOW_MINUTES: frozenset[int] = frozenset(
    {5, 10, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440}
)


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
    worker_run_window_minutes: int = Field(default=60, alias="WORKER_RUN_WINDOW_MINUTES")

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
    llm_max_num_ctx: int = Field(default=65536, alias="LLM_MAX_NUM_CTX", ge=2048, le=1048576)
    llm_num_ctx: int = Field(default=8192, alias="LLM_NUM_CTX", ge=2048, le=1048576)
    llm_gpu_budget_gib: float | None = Field(
        default=None, alias="LLM_GPU_BUDGET_GIB", ge=4.0, le=512.0
    )
    llm_kv_cache_type: Literal["q8_0", "f16"] = Field(default="q8_0", alias="LLM_KV_CACHE_TYPE")
    llm_transcriber_vram_gib: float = Field(
        default=1.5, alias="LLM_TRANSCRIBER_VRAM_GIB", ge=0.0, le=32.0
    )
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

    # Milestone 1i: Level-1 host-native transcriber & audio cache infra (env-only, FR-AUD-09)
    transcriber_runtime: Literal["whisper_server"] = Field(
        default="whisper_server", alias="TRANSCRIBER_RUNTIME"
    )
    transcriber_base_url: str = Field(default="", alias="TRANSCRIBER_BASE_URL")
    transcriber_api_key: str = Field(default="", alias="TRANSCRIBER_API_KEY")
    transcriber_engine: str = Field(default="whisper.cpp", alias="TRANSCRIBER_ENGINE")
    transcriber_model: str = Field(default="large-v3-turbo-q8_0", alias="TRANSCRIBER_MODEL")
    transcriber_build: str = Field(default="", alias="TRANSCRIBER_BUILD")
    transcriber_vad_available: bool = Field(default=True, alias="TRANSCRIBER_VAD_AVAILABLE")
    transcriber_health_cache_seconds: int = Field(
        default=30, alias="TRANSCRIBER_HEALTH_CACHE_SECONDS", ge=5, le=300
    )
    audio_cache_dir: str = Field(default="/var/lib/smartrss/audio", alias="AUDIO_CACHE_DIR")
    audio_ceiling_max_file_mb: int = Field(
        default=500, alias="AUDIO_CEILING_MAX_FILE_MB", ge=50, le=2048
    )
    audio_ceiling_max_duration_minutes: int = Field(
        default=360, alias="AUDIO_CEILING_MAX_DURATION_MINUTES", ge=30, le=720
    )
    audio_ceiling_max_cache_gb: int = Field(
        default=100, alias="AUDIO_CEILING_MAX_CACHE_GB", ge=1, le=1000
    )
    audio_ceiling_max_retention_days: int = Field(
        default=365, alias="AUDIO_CEILING_MAX_RETENTION_DAYS", ge=1, le=3650
    )

    # Milestone 1l: Model evaluation Level-1 settings (env-only, NFR-SEC-06, ADR 0008)
    hhem_base_url: str = Field(default="", alias="HHEM_BASE_URL")
    hhem_timeout_seconds: int = Field(default=120, alias="HHEM_TIMEOUT_SECONDS", ge=5, le=600)
    eval_daily_gpu_hours_budget: float = Field(
        default=4.0, alias="EVAL_DAILY_GPU_HOURS_BUDGET", ge=0.25, le=24.0
    )
    eval_default_judge_model: str = Field(default="qwen3.5:122b", alias="EVAL_DEFAULT_JUDGE_MODEL")

    synclog_strict_guard: bool = Field(default=False, alias="SYNCLOG_STRICT_GUARD")
    fts_language: str = Field(default="english", alias="FTS_LANGUAGE")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @field_validator("worker_run_window_minutes")
    @classmethod
    def _validate_worker_run_window_minutes(cls, value: int) -> int:
        if value not in ALLOWED_RUN_WINDOW_MINUTES:
            allowed = ", ".join(str(v) for v in sorted(ALLOWED_RUN_WINDOW_MINUTES))
            raise ValueError(
                f"WORKER_RUN_WINDOW_MINUTES must be a divisor of 1440 in [5, 1440] "
                f"({allowed}); got {value}"
            )
        return value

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

    @field_validator("llm_base_url", "llm_embed_base_url", "transcriber_base_url", "hhem_base_url")
    @classmethod
    def _validate_llm_base_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        parsed = urlsplit(cleaned)
        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError("Base URL must use http:// or https:// scheme")
        if not parsed.hostname:
            raise ValueError("Base URL must include a non-empty host")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Base URL must not embed credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("Base URL must not contain a query string or fragment")
        return cleaned.rstrip("/")

    @field_validator("transcriber_api_key")
    @classmethod
    def _validate_transcriber_api_key(cls, value: str) -> str:
        if len(value) > 512:
            raise ValueError("TRANSCRIBER_API_KEY must be <= 512 characters")
        return value

    @field_validator("transcriber_engine")
    @classmethod
    def _validate_transcriber_engine(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 64:
            raise ValueError("TRANSCRIBER_ENGINE must be 1..64 non-whitespace characters")
        return cleaned

    @field_validator("transcriber_model")
    @classmethod
    def _validate_transcriber_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 200:
            raise ValueError("TRANSCRIBER_MODEL must be 1..200 non-whitespace characters")
        return cleaned

    @field_validator("transcriber_build")
    @classmethod
    def _validate_transcriber_build(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) > 128:
            raise ValueError("TRANSCRIBER_BUILD must be <= 128 characters")
        return cleaned

    @field_validator("audio_cache_dir")
    @classmethod
    def _validate_audio_cache_dir(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not cleaned.startswith("/"):
            raise ValueError("AUDIO_CACHE_DIR must be a non-empty absolute path")
        return cleaned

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

    @field_validator("eval_default_judge_model")
    @classmethod
    def _validate_eval_default_judge_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 200:
            raise ValueError("EVAL_DEFAULT_JUDGE_MODEL must be 1..200 non-whitespace characters")
        return cleaned

    @field_validator("llm_gpu_budget_gib", mode="before")
    @classmethod
    def _empty_gpu_budget_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_llm_num_ctx_ceiling(self) -> Settings:
        if self.llm_num_ctx > self.llm_max_num_ctx:
            raise ValueError(
                f"LLM_NUM_CTX ({self.llm_num_ctx}) cannot exceed "
                f"LLM_MAX_NUM_CTX ({self.llm_max_num_ctx})"
            )
        return self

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

    @property
    def transcriber_configured(self) -> bool:
        return bool(self.transcriber_base_url)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached process settings."""
    return Settings()
