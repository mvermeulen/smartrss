"""Dual-runtime operator-configured local LLMAdapter (Ollama & llama.cpp, §2.3, §4)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from smartrss.config import Settings, redact_secret
from smartrss.llm.profiles import (
    LLMRuntimeName,
    get_runtime_profile,
    is_context_length_400,
    is_thinking_unsupported_400,
    normalize_client_error_signature,
    normalize_ollama_model_tag,
)
from smartrss.llm.prompts import estimate_tokens
from smartrss.llm.schema import (
    EnrichmentOutput,
    NormalizedTag,
    enrichment_json_schema,
    extract_and_validate_enrichment,
    format_validation_errors,
)

logger = logging.getLogger(__name__)

MAX_LLM_RESPONSE_BYTES = 1_048_576  # 1 MiB streaming cap (S5, S6)
MAX_PARSE_RETRIES = 2
HEALTH_PROBE_TIMEOUT_SECONDS = 5.0
UNLOAD_TIMEOUT_SECONDS = 5.0
MAX_CORRECTIVE_TURN_CHARS = 900  # Strictly <= ~300 tokens inside RETRY_BUDGET_TOKENS (W-07)


class LLMAdapterError(RuntimeError):
    """Base error for all LLMAdapter failures."""


class LLMUnconfiguredError(LLMAdapterError):
    """Raised when LLM_BASE_URL is empty."""


class LLMUnavailableError(LLMAdapterError):
    """Slot-level transient runtime outage (connect, timeout, 429/5xx)."""


class LLMModelNotFoundError(LLMAdapterError):
    """Slot-level model missing (HTTP 404 from runtime)."""


class LLMAuthError(LLMAdapterError):
    """Slot-level authentication/authorization failure (HTTP 401/403, W-01-F1)."""


class LLMConfigOverflowError(LLMAdapterError):
    """Slot-level config error: fixed prompt sections exceed server n_ctx before article (H-02)."""


class LLMResponseTooLargeError(LLMAdapterError):
    """Item-deterministic error: streaming LLM response exceeded 1 MiB (S5)."""


class LLMContextLengthError(LLMAdapterError):
    """Item-deterministic error: runtime returned HTTP 400 context-length overflow."""


class LLMContextTruncatedError(LLMAdapterError):
    """Item-deterministic error: prompt_tokens indicates silent context truncation (W-07)."""


class LLMClientError(LLMAdapterError):
    """Non-context HTTP 4xx error carrying normalized signature for config-error guard (W-01-F1)."""

    def __init__(self, message: str, *, status_code: int, error_body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_body = error_body
        self.signature = normalize_client_error_signature(status_code, error_body)


class EnrichmentParseError(LLMAdapterError):
    """Item-deterministic error: schema validation failed after MAX_PARSE_RETRIES."""

    def __init__(self, message: str, *, parse_retries: int, metrics: LLMCallMetrics) -> None:
        super().__init__(message)
        self.parse_retries = parse_retries
        self.metrics = metrics


@dataclass(slots=True)
class LLMCallMetrics:
    """Normalized LLM phase timings and token counts across parse-retry attempts."""

    model_name: str
    prompt_eval_ms: int | None = None
    generation_ms: int | None = None
    total_latency_ms: int = 0
    prompt_tokens: int | None = None  # Evaluated prompt tokens (GPU work, W-07-F1)
    completion_tokens: int | None = None
    tokens_per_sec: float | None = None
    parse_retries: int = 0

    def finalize_tokens_per_sec(self, fallback_tps: float | None = None) -> None:
        if (
            self.completion_tokens is not None
            and self.completion_tokens > 0
            and self.generation_ms is not None
            and self.generation_ms > 0
        ):
            self.tokens_per_sec = round(self.completion_tokens / (self.generation_ms / 1000.0), 2)
        elif fallback_tps is not None and fallback_tps > 0:
            self.tokens_per_sec = round(fallback_tps, 2)


@dataclass(frozen=True, slots=True)
class EnrichmentCallResult:
    """Successful validated enrichment output paired with tags and metrics."""

    output: EnrichmentOutput
    tags: list[NormalizedTag]
    metrics: LLMCallMetrics


@dataclass(frozen=True, slots=True)
class LLMHealthStatus:
    """Cached non-blocking health probe result for API/CLI/worker."""

    configured: bool
    runtime: LLMRuntimeName
    model_name: str
    status: Literal["ok", "unconfigured", "model_missing", "unreachable"]
    available_models_count: int
    checked_at: datetime
    available_models: list[str] = field(default_factory=list)
    server_n_ctx: int | None = None
    unavailable_since: datetime | None = None
    breaker_open: bool = False
    error: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class LLMUnloadResult:
    """Best-effort Ollama keep_alive=0 unload result on pause (Q-7)."""

    attempted: bool
    unloaded_models: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


def _sum_opt_int(a: int | None, b: int | None) -> int | None:
    if a is None:
        return b
    if b is None:
        return a
    return a + b


class LLMAdapter:
    """Operator-configured HTTP adapter for host-native Ollama and llama.cpp (S2, W-12)."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._profile = get_runtime_profile(settings.llm_runtime)
        self._supports_think_param = settings.llm_disable_thinking
        self._server_n_ctx: int | None = None
        self._health_lock = asyncio.Lock()
        self._cached_health: tuple[float, str, LLMHealthStatus] | None = None

        headers: dict[str, str] = {"Accept": "application/json"}
        if settings.llm_api_key:
            headers["Authorization"] = f"Bearer {settings.llm_api_key}"

        client_kwargs: dict[str, Any] = {
            "follow_redirects": False,
            "trust_env": False,  # W-12: never route prompts/API key through HTTP(S)_PROXY
            "headers": headers,
            "timeout": httpx.Timeout(
                connect=10.0,
                read=float(settings.llm_timeout_seconds),
                write=30.0,
                pool=10.0,
            ),
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.AsyncClient(**client_kwargs)

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def configured(self) -> bool:
        return bool(self._settings.llm_base_url)

    @property
    def runtime(self) -> LLMRuntimeName:
        return self._settings.llm_runtime

    @property
    def effective_num_ctx(self) -> int:
        if self._server_n_ctx is not None and self._server_n_ctx > 0:
            return min(self._settings.llm_num_ctx, self._server_n_ctx)
        return self._settings.llm_num_ctx

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> LLMAdapter:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    def _redact(self, text: str) -> str:
        return redact_secret(text, self._settings.llm_api_key)

    def _require_base_url(self) -> str:
        if not self._settings.llm_base_url:
            raise LLMUnconfiguredError("LLM_BASE_URL is not configured")
        return self._settings.llm_base_url

    async def _read_bounded_bytes(self, response: httpx.Response) -> bytes:
        buf = bytearray()
        async for chunk in response.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > MAX_LLM_RESPONSE_BYTES:
                raise LLMResponseTooLargeError(
                    f"LLM response exceeded {MAX_LLM_RESPONSE_BYTES} byte limit"
                )
        return bytes(buf)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> tuple[int, bytes]:
        base = self._require_base_url()
        url = f"{base}{path}"
        eff_timeout = timeout_seconds or float(self._settings.llm_timeout_seconds)
        try:
            async with (
                asyncio.timeout(eff_timeout),
                self._client.stream(
                    method,
                    url,
                    json=json_body,
                    timeout=httpx.Timeout(
                        connect=min(10.0, eff_timeout),
                        read=eff_timeout,
                        write=min(30.0, eff_timeout),
                        pool=min(10.0, eff_timeout),
                    ),
                ) as response,
            ):
                if 300 <= response.status_code < 400:
                    raise LLMUnavailableError(
                        f"LLM endpoint returned redirect HTTP {response.status_code} (refused)"
                    )
                body = await self._read_bounded_bytes(response)
                return response.status_code, body
        except LLMAdapterError:
            raise
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise LLMUnavailableError(self._redact(f"LLM request timed out: {exc}")) from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailableError(
                self._redact(f"LLM transport error ({type(exc).__name__}): {exc}")
            ) from exc

    def _build_chat_payload(
        self,
        messages: list[dict[str, str]],
        *,
        model: str,
        include_think_param: bool,
    ) -> dict[str, Any]:
        schema = enrichment_json_schema()
        if self._profile.name == "ollama":
            payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "stream": False,
                "format": schema,
                "keep_alive": self._settings.llm_keep_alive,
                "options": {
                    "temperature": self._settings.llm_temperature,
                    "num_ctx": self._settings.llm_num_ctx,
                    "num_predict": self._settings.llm_max_output_tokens,
                },
            }
            if include_think_param:
                payload["think"] = False
            return payload

        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "temperature": self._settings.llm_temperature,
            "max_tokens": self._settings.llm_max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "item_enrichment",
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        if include_think_param:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        return payload

    def _parse_runtime_response(
        self,
        raw_body: bytes,
    ) -> tuple[str, int | None, int | None, int | None, int | None, int | None, float | None]:
        """Extract (content, eval_prompt_tokens, total_prompt_tokens, completion_tokens,
        prompt_eval_ms, generation_ms, fallback_tps)."""
        try:
            data = json.loads(raw_body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise LLMUnavailableError(f"LLM returned invalid JSON envelope: {exc}") from exc
        if not isinstance(data, dict):
            raise LLMUnavailableError("LLM response envelope was not a JSON object")

        if self._profile.name == "ollama":
            msg = data.get("message")
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), str):
                raise LLMUnavailableError("Ollama response missing message.content")
            content = msg["content"]
            eval_prompt = data.get("prompt_eval_count")
            eval_prompt_int = int(eval_prompt) if isinstance(eval_prompt, int) else None
            comp = data.get("eval_count")
            comp_int = int(comp) if isinstance(comp, int) else None
            p_ns = data.get("prompt_eval_duration")
            g_ns = data.get("eval_duration")
            p_ms = round(p_ns / 1_000_000) if isinstance(p_ns, (int, float)) else None
            g_ms = round(g_ns / 1_000_000) if isinstance(g_ns, (int, float)) else None
            return content, eval_prompt_int, eval_prompt_int, comp_int, p_ms, g_ms, None

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMUnavailableError("llama.cpp response missing choices[0]")
        first = choices[0]
        msg = first.get("message") if isinstance(first, dict) else None
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), str):
            raise LLMUnavailableError("llama.cpp response missing choices[0].message.content")
        content = msg["content"]

        raw_usage = data.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        raw_timings = data.get("timings")
        timings: dict[str, Any] = raw_timings if isinstance(raw_timings, dict) else {}

        usage_prompt = usage.get("prompt_tokens")
        usage_prompt_int = int(usage_prompt) if isinstance(usage_prompt, int) else None
        usage_comp = usage.get("completion_tokens")
        usage_comp_int = int(usage_comp) if isinstance(usage_comp, int) else None

        prompt_n = timings.get("prompt_n")
        cache_n = timings.get("cache_n")
        if isinstance(prompt_n, int):
            eval_prompt_int = prompt_n
            cache_int = cache_n if isinstance(cache_n, int) else 0
            total_prompt_int: int | None = prompt_n + cache_int
        else:
            eval_prompt_int = usage_prompt_int
            total_prompt_int = usage_prompt_int

        p_ms_raw = timings.get("prompt_ms")
        g_ms_raw = timings.get("predicted_ms")
        p_ms = round(p_ms_raw) if isinstance(p_ms_raw, (int, float)) else None
        g_ms = round(g_ms_raw) if isinstance(g_ms_raw, (int, float)) else None
        tps_raw = timings.get("predicted_per_second")
        fallback_tps = float(tps_raw) if isinstance(tps_raw, (int, float)) else None
        return content, eval_prompt_int, total_prompt_int, usage_comp_int, p_ms, g_ms, fallback_tps

    async def _single_chat_turn(
        self,
        messages: list[dict[str, str]],
        *,
        model: str,
    ) -> tuple[str, int | None, int | None, int | None, int | None, int | None, float | None]:
        include_think = self._supports_think_param
        payload = self._build_chat_payload(messages, model=model, include_think_param=include_think)
        status_code, body = await self._request_json(
            "POST",
            self._profile.chat_path,
            json_body=payload,
        )

        # Body-matched HTTP 400 fallback for unsupported thinking parameter (W-18)
        if status_code == 400 and include_think:
            body_text = body.decode("utf-8", errors="replace")
            if is_thinking_unsupported_400(self._profile.name, body_text):
                logger.info(
                    "llm_thinking_param_unsupported_fallback",
                    extra={"runtime": self._profile.name, "model": model},
                )
                self._supports_think_param = False
                payload = self._build_chat_payload(messages, model=model, include_think_param=False)
                status_code, body = await self._request_json(
                    "POST",
                    self._profile.chat_path,
                    json_body=payload,
                )

        if status_code == 200:
            return self._parse_runtime_response(body)

        body_text = self._redact(body.decode("utf-8", errors="replace")[:500])
        if status_code in (429, 500, 502, 503, 504):
            raise LLMUnavailableError(f"LLM HTTP {status_code}: {body_text}")
        if status_code == 404:
            raise LLMModelNotFoundError(f"LLM model not found (HTTP 404): {body_text}")
        if status_code in (401, 403):
            raise LLMAuthError(f"LLM authentication failed (HTTP {status_code}): {body_text}")
        if status_code == 400 and is_context_length_400(body_text):
            raise LLMContextLengthError(f"LLM context length exceeded (HTTP 400): {body_text}")
        raise LLMClientError(
            f"LLM client error (HTTP {status_code}): {body_text}",
            status_code=status_code,
            error_body=body_text,
        )

    def _verify_attempt0_prompt_tokens(
        self,
        *,
        total_prompt_tokens: int | None,
        estimated_prompt_tokens: int | None,
        estimated_system_tokens: int | None,
    ) -> None:
        """Check runtime prompt_tokens for estimate drift and silent truncation (W-07, W-07-F1)."""
        if total_prompt_tokens is None:
            return

        # On Ollama, implausibly low prompt_eval_count (< 0.5x system estimate) signals KV-cache hit
        if (
            self._profile.name == "ollama"
            and estimated_system_tokens is not None
            and estimated_system_tokens > 0
            and total_prompt_tokens < estimated_system_tokens * 0.5
        ):
            logger.debug(
                "llm_prompt_cache_hit_detected",
                extra={
                    "reported_prompt_tokens": total_prompt_tokens,
                    "estimated_system_tokens": estimated_system_tokens,
                },
            )
            return

        if (
            estimated_prompt_tokens is not None
            and estimated_prompt_tokens > 0
            and total_prompt_tokens > estimated_prompt_tokens * 1.15
        ):
            logger.warning(
                "llm_prompt_token_estimate_drift",
                extra={
                    "estimated_prompt_tokens": estimated_prompt_tokens,
                    "actual_prompt_tokens": total_prompt_tokens,
                },
            )

        truncation_threshold = self.effective_num_ctx - self._settings.llm_max_output_tokens
        if truncation_threshold > 0 and total_prompt_tokens >= truncation_threshold:
            raise LLMContextTruncatedError(
                f"Prompt tokens ({total_prompt_tokens}) reached truncation threshold "
                f"({truncation_threshold} for num_ctx={self.effective_num_ctx})"
            )

    async def enrich(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        estimated_prompt_tokens: int | None = None,
        estimated_system_tokens: int | None = None,
    ) -> EnrichmentCallResult:
        """Call the local LLM with bounded parse-retry recovery and strict schema validation."""
        eff_model = (model or self._settings.llm_chat_model).strip()
        metrics = LLMCallMetrics(model_name=eff_model)
        started = time.monotonic()
        last_fallback_tps: float | None = None
        last_error_summary = ""

        for attempt in range(MAX_PARSE_RETRIES + 1):
            turn_messages = list(messages)
            if attempt > 0:
                corrective = (
                    "Your previous response did not match the required JSON schema. "
                    f"Validation error: {last_error_summary}. "
                    "Return ONLY a valid JSON object with keys: tldr, takeaways (2-5 items), "
                    "tags (1-6 kebab-case strings), depth_type, relevance_tier (integer 1-5), "
                    "relevance_rationale."
                )[:MAX_CORRECTIVE_TURN_CHARS]
                turn_messages.append({"role": "user", "content": corrective})

            (
                content,
                eval_prompt_tokens,
                total_prompt_tokens,
                comp_tokens,
                p_ms,
                g_ms,
                fallback_tps,
            ) = await self._single_chat_turn(turn_messages, model=eff_model)

            metrics.prompt_tokens = _sum_opt_int(metrics.prompt_tokens, eval_prompt_tokens)
            metrics.completion_tokens = _sum_opt_int(metrics.completion_tokens, comp_tokens)
            metrics.prompt_eval_ms = _sum_opt_int(metrics.prompt_eval_ms, p_ms)
            metrics.generation_ms = _sum_opt_int(metrics.generation_ms, g_ms)
            if fallback_tps is not None:
                last_fallback_tps = fallback_tps

            if attempt == 0:
                est_sys = (
                    estimated_system_tokens
                    if estimated_system_tokens is not None
                    else (
                        estimate_tokens(messages[0]["content"])
                        if messages and messages[0].get("role") == "system"
                        else None
                    )
                )
                self._verify_attempt0_prompt_tokens(
                    total_prompt_tokens=total_prompt_tokens,
                    estimated_prompt_tokens=estimated_prompt_tokens,
                    estimated_system_tokens=est_sys,
                )

            try:
                output, tag_pairs = extract_and_validate_enrichment(
                    content,
                    require_nonempty_tags=(attempt < MAX_PARSE_RETRIES),
                )
                metrics.parse_retries = attempt
                metrics.total_latency_ms = max(0, int((time.monotonic() - started) * 1000))
                metrics.finalize_tokens_per_sec(last_fallback_tps)
                return EnrichmentCallResult(output=output, tags=tag_pairs, metrics=metrics)
            except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                last_error_summary = format_validation_errors(exc)
                metrics.parse_retries = attempt

        metrics.total_latency_ms = max(0, int((time.monotonic() - started) * 1000))
        metrics.finalize_tokens_per_sec(last_fallback_tps)
        raise EnrichmentParseError(
            f"Enrichment JSON validation failed after {MAX_PARSE_RETRIES} retries: "
            f"{last_error_summary}",
            parse_retries=MAX_PARSE_RETRIES,
            metrics=metrics,
        )

    async def check_llm_health(
        self,
        *,
        force: bool = False,
        model: str | None = None,
    ) -> LLMHealthStatus:
        """Non-blocking, TTL-cached health probe for the effective model (§4.3, H-01-F1)."""
        effective_model = (model or "").strip() or self._settings.llm_chat_model
        now_mono = time.monotonic()
        if not force and self._cached_health is not None:
            cached_at, cached_model, cached_status = self._cached_health
            if cached_model == effective_model and (now_mono - cached_at) < float(
                self._settings.llm_health_cache_seconds
            ):
                return cached_status

        async with self._health_lock:
            now_mono = time.monotonic()
            if not force and self._cached_health is not None:
                cached_at, cached_model, cached_status = self._cached_health
                if cached_model == effective_model and (now_mono - cached_at) < float(
                    self._settings.llm_health_cache_seconds
                ):
                    return cached_status

            status_obj = await self._probe_health_uncached(model=effective_model)
            self._cached_health = (time.monotonic(), effective_model, status_obj)
            return status_obj

    async def _probe_health_uncached(
        self,
        *,
        model: str | None = None,
    ) -> LLMHealthStatus:
        checked_at = datetime.now(UTC)
        model_name = (model or "").strip() or self._settings.llm_chat_model
        if not self._settings.llm_base_url:
            return LLMHealthStatus(
                configured=False,
                runtime=self._profile.name,
                model_name=model_name,
                status="unconfigured",
                available_models_count=0,
                available_models=[],
                checked_at=checked_at,
            )

        try:
            if self._profile.name == "ollama":
                code, body = await self._request_json(
                    "GET",
                    self._profile.models_path,
                    timeout_seconds=HEALTH_PROBE_TIMEOUT_SECONDS,
                )
                if code in (401, 403):
                    return LLMHealthStatus(
                        configured=True,
                        runtime=self._profile.name,
                        model_name=model_name,
                        status="unreachable",
                        available_models_count=0,
                        available_models=[],
                        checked_at=checked_at,
                        error=f"Authentication failed (HTTP {code})",
                    )
                if code != 200:
                    return LLMHealthStatus(
                        configured=True,
                        runtime=self._profile.name,
                        model_name=model_name,
                        status="unreachable",
                        available_models_count=0,
                        available_models=[],
                        checked_at=checked_at,
                        error=f"Ollama /api/tags returned HTTP {code}",
                    )
                data = json.loads(body.decode("utf-8", errors="replace"))
                raw_models = data.get("models") if isinstance(data, dict) else []
                names = [
                    str(m.get("name", "")).strip()
                    for m in (raw_models if isinstance(raw_models, list) else [])
                    if isinstance(m, dict) and str(m.get("name", "")).strip()
                ]
                norm_available = {normalize_ollama_model_tag(n) for n in names}
                if normalize_ollama_model_tag(model_name) in norm_available:
                    return LLMHealthStatus(
                        configured=True,
                        runtime=self._profile.name,
                        model_name=model_name,
                        status="ok",
                        available_models_count=len(names),
                        available_models=names,
                        checked_at=checked_at,
                    )
                return LLMHealthStatus(
                    configured=True,
                    runtime=self._profile.name,
                    model_name=model_name,
                    status="model_missing",
                    available_models_count=len(names),
                    available_models=names,
                    checked_at=checked_at,
                    error=f"Model '{model_name}' not found in Ollama /api/tags",
                )

            # llama.cpp probe: /health + /v1/models + best-effort /props (W-07, H-01-F1, H-02-F1)
            h_code, _ = await self._request_json(
                "GET",
                self._profile.health_path,
                timeout_seconds=HEALTH_PROBE_TIMEOUT_SECONDS,
            )
            if h_code != 200:
                return LLMHealthStatus(
                    configured=True,
                    runtime=self._profile.name,
                    model_name=model_name,
                    status="unreachable",
                    available_models_count=0,
                    available_models=[],
                    checked_at=checked_at,
                    error=f"llama.cpp /health returned HTTP {h_code}",
                )

            m_code, m_body = await self._request_json(
                "GET",
                self._profile.models_path,
                timeout_seconds=HEALTH_PROBE_TIMEOUT_SECONDS,
            )
            names = []
            match_names: set[str] = set()
            meta_n_ctx: int | None = None
            if m_code == 200:
                m_data = json.loads(m_body.decode("utf-8", errors="replace"))
                entries = m_data.get("data") if isinstance(m_data, dict) else []
                if isinstance(entries, list):
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        entry_id = str(entry.get("id", "")).strip()
                        if entry_id:
                            names.append(entry_id)
                            match_names.add(entry_id)
                        aliases = entry.get("aliases")
                        if isinstance(aliases, list):
                            for alias in aliases:
                                alias_s = str(alias).strip()
                                if alias_s:
                                    match_names.add(alias_s)
                        meta = entry.get("meta")
                        if meta_n_ctx is None and isinstance(meta, dict):
                            raw_meta_ctx = meta.get("n_ctx")
                            if isinstance(raw_meta_ctx, int) and raw_meta_ctx > 0:
                                meta_n_ctx = raw_meta_ctx

            server_n_ctx: int | None = None
            if self._profile.props_path:
                try:
                    p_code, p_body = await self._request_json(
                        "GET",
                        self._profile.props_path,
                        timeout_seconds=HEALTH_PROBE_TIMEOUT_SECONDS,
                    )
                    if p_code == 200:
                        p_data = json.loads(p_body.decode("utf-8", errors="replace"))
                        if isinstance(p_data, dict):
                            gen_settings = p_data.get("default_generation_settings")
                            if isinstance(gen_settings, dict):
                                raw_ctx = gen_settings.get("n_ctx")
                                if isinstance(raw_ctx, int) and raw_ctx > 0:
                                    server_n_ctx = raw_ctx
                except Exception as exc:
                    logger.debug("llama.cpp /props probe failed: %s", exc)

            if server_n_ctx is None and meta_n_ctx is not None:
                server_n_ctx = meta_n_ctx
            if server_n_ctx is not None:
                self._server_n_ctx = server_n_ctx

            warnings: list[str] = []
            if server_n_ctx is not None and server_n_ctx < self._settings.llm_num_ctx:
                warnings.append(
                    f"Server per-slot context ({server_n_ctx}) is smaller than LLM_NUM_CTX "
                    f"({self._settings.llm_num_ctx}); effective context is clamped to "
                    f"{server_n_ctx}. Start llama-server with -c {self._settings.llm_num_ctx} "
                    "-np 1."
                )

            if match_names and model_name not in match_names:
                if len(names) == 1:
                    # H-01-F2 policy (b): single-model llama-server ignores the chat request's
                    # model field and serves its loaded GGUF, so warn instead of wedging breaker.
                    warnings.append(
                        f"Model name '{model_name}' did not match llama-server's served model "
                        f"'{names[0]}'; in single-model mode llama-server still serves it. "
                        f"Pass -a '{model_name}' to llama-server (or set LLM_CHAT_MODEL) "
                        "to silence this warning."
                    )
                else:
                    return LLMHealthStatus(
                        configured=True,
                        runtime=self._profile.name,
                        model_name=model_name,
                        status="model_missing",
                        available_models_count=len(names),
                        available_models=names,
                        server_n_ctx=server_n_ctx,
                        checked_at=checked_at,
                        error=f"Model '{model_name}' not listed in llama.cpp /v1/models",
                        warnings=warnings,
                    )

            return LLMHealthStatus(
                configured=True,
                runtime=self._profile.name,
                model_name=model_name,
                status="ok",
                available_models_count=len(names),
                available_models=names,
                server_n_ctx=server_n_ctx,
                checked_at=checked_at,
                warnings=warnings,
            )
        except Exception as exc:
            return LLMHealthStatus(
                configured=True,
                runtime=self._profile.name,
                model_name=model_name,
                status="unreachable",
                available_models_count=0,
                available_models=[],
                checked_at=checked_at,
                error=self._redact(str(exc))[:300],
            )

    async def unload_models(self, models: Sequence[str | None]) -> LLMUnloadResult:
        """Best-effort Ollama keep_alive=0 unload on pause (Q-7; no-op on llamacpp)."""
        if not self._settings.llm_base_url or not self._profile.supports_keep_alive:
            return LLMUnloadResult(attempted=False)

        unique_models: list[str] = []
        seen: set[str] = set()
        for raw in models:
            if not raw:
                continue
            cleaned = raw.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                unique_models.append(cleaned)

        if not unique_models:
            return LLMUnloadResult(attempted=False)

        unloaded: list[str] = []
        errors: dict[str, str] = {}
        for model_name in unique_models:
            try:
                code, body = await self._request_json(
                    "POST",
                    self._profile.chat_path,
                    json_body={"model": model_name, "messages": [], "keep_alive": 0},
                    timeout_seconds=UNLOAD_TIMEOUT_SECONDS,
                )
                if code == 200:
                    unloaded.append(model_name)
                else:
                    msg = self._redact(body.decode("utf-8", errors="replace")[:200])
                    errors[model_name] = f"HTTP {code}: {msg}"
            except Exception as exc:
                errors[model_name] = self._redact(str(exc))[:200]

        logger.info(
            "llm_unload_on_pause",
            extra={"unloaded_models": unloaded, "errors": errors},
        )
        return LLMUnloadResult(attempted=True, unloaded_models=unloaded, errors=errors)
