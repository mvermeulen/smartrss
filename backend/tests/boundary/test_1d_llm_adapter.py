"""Boundary contract tests for LLMAdapter against Ollama & llama.cpp fixtures (1d-T05)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from smartrss.config import Settings
from smartrss.llm.adapter import (
    MAX_LLM_RESPONSE_BYTES,
    EnrichmentParseError,
    LLMAdapter,
    LLMAuthError,
    LLMClientError,
    LLMContextLengthError,
    LLMContextTruncatedError,
    LLMModelNotFoundError,
    LLMResponseTooLargeError,
    LLMUnavailableError,
)
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    BuiltEnrichmentPrompt,
    build_enrichment_prompt,
)

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "llm"


def _load_fixture(name: str) -> dict[str, Any]:
    return dict(json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8")))


VALID_ENRICHMENT_JSON = json.dumps(
    {
        "tldr": "Detailed guide to PostgreSQL visibility maps and index-only scans.",
        "takeaways": [
            "Visibility map bits mark all-visible heap pages.",
            "Index-only scans avoid heap fetches when pages are all-visible.",
        ],
        "depth_type": "deep-dive",
        "relevance_tier": 4,
        "relevance_rationale": "Strong match for database engineering focus.",
        "tags": ["PostgreSQL", "Databases", "Indexing"],
    }
)


def _sample_prompt(content: str = "Sample article text about PostgreSQL.") -> BuiltEnrichmentPrompt:
    return build_enrichment_prompt(
        system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
        user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
        feed_title="DB Blog",
        feed_curation_instructions="",
        interest_profile_markdown="Prefer databases and distributed systems.",
        item_title="Postgres Internals",
        item_author="Alice",
        item_raw_url="https://example.com/pg",
        item_published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC),
        item_extraction_status="ok",
        item_extracted_text=content,
        item_raw_summary=None,
    )


def _ollama_ok_body(
    content: str = VALID_ENRICHMENT_JSON,
    *,
    prompt_eval_count: int = 380,
    eval_count: int = 120,
    prompt_eval_duration_ns: int = 1_250_000_000,
    eval_duration_ns: int = 4_000_000_000,
) -> dict[str, Any]:
    return {
        "model": "qwen3.5:35b-a3b-q8_0-ctx256k",
        "message": {"role": "assistant", "content": content},
        "done": True,
        "prompt_eval_count": prompt_eval_count,
        "eval_count": eval_count,
        "prompt_eval_duration": prompt_eval_duration_ns,
        "eval_duration": eval_duration_ns,
    }


def _llamacpp_ok_body(
    content: str = VALID_ENRICHMENT_JSON,
    *,
    prompt_n: int = 380,
    cache_n: int = 0,
    predicted_n: int = 120,
    prompt_ms: float = 950.0,
    predicted_ms: float = 3200.0,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-123",
        "model": "qwen3.5-35b-a3b",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": prompt_n, "completion_tokens": predicted_n},
        "timings": {
            "prompt_n": prompt_n,
            "cache_n": cache_n,
            "predicted_n": predicted_n,
            "prompt_ms": prompt_ms,
            "predicted_ms": predicted_ms,
        },
    }


@pytest.mark.asyncio
async def test_1d_t05_recorded_ollama_and_llamacpp_contract_fixtures() -> None:
    """H-04 / T7: Exercise LLMAdapter against recorded Ollama 0.40.18 & llama.cpp fixtures."""
    ollama_tags = _load_fixture("ollama_tags.json")
    ollama_cold = _load_fixture("ollama_chat_cold.json")
    ollama_warm = _load_fixture("ollama_chat_warm.json")
    ollama_calls = 0

    def ollama_handler(req: httpx.Request) -> httpx.Response:
        nonlocal ollama_calls
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=ollama_tags)
        if req.url.path == "/api/chat":
            ollama_calls += 1
            return httpx.Response(200, json=ollama_cold if ollama_calls == 1 else ollama_warm)
        return httpx.Response(404)

    settings_ol = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
    )
    ol_adapter = LLMAdapter(settings_ol, transport=httpx.MockTransport(ollama_handler))
    try:
        h = await ol_adapter.check_llm_health(force=True)
        assert h.status == "ok" and h.available_models_count >= 1
        # Effective model override missing -> status="model_missing" (H-01, H-01-F1)
        h_miss = await ol_adapter.check_llm_health(force=True, model="nonexistent:7b")
        assert h_miss.status == "model_missing" and "nonexistent:7b" in (h_miss.error or "")
        assert h_miss.model_name == "nonexistent:7b"

        p = _sample_prompt()
        r_cold = await ol_adapter.enrich(
            p.messages,
            estimated_prompt_tokens=p.estimated_prompt_tokens,
            estimated_system_tokens=p.estimated_system_tokens,
        )
        r_warm = await ol_adapter.enrich(
            p.messages,
            estimated_prompt_tokens=p.estimated_prompt_tokens,
            estimated_system_tokens=p.estimated_system_tokens,
        )
        assert r_cold.output.tldr and r_warm.output.tldr
        assert r_cold.metrics.prompt_tokens == ollama_cold["prompt_eval_count"]
        assert r_warm.metrics.prompt_tokens == ollama_warm["prompt_eval_count"]
        assert (r_warm.metrics.prompt_eval_ms or 0) < (r_cold.metrics.prompt_eval_ms or 0)
    finally:
        await ol_adapter.aclose()

    lc_health = _load_fixture("llamacpp_health.json")
    lc_models = _load_fixture("llamacpp_models.json")
    lc_props = _load_fixture("llamacpp_props.json")
    lc_cold = _load_fixture("llamacpp_chat_cold.json")
    lc_warm = _load_fixture("llamacpp_chat_warm.json")
    recorded_lc_model = lc_models["data"][0]["id"]
    lc_calls = 0

    def lc_handler(req: httpx.Request) -> httpx.Response:
        nonlocal lc_calls
        if req.url.path == "/health":
            return httpx.Response(200, json=lc_health)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json=lc_models)
        if req.url.path == "/props":
            return httpx.Response(200, json=lc_props)
        if req.url.path == "/v1/chat/completions":
            lc_calls += 1
            return httpx.Response(200, json=lc_cold if lc_calls == 1 else lc_warm)
        return httpx.Response(404)

    # Deliberately set LLM_CHAT_MODEL to an absent default and LLM_NUM_CTX > recorded n_ctx (8192)
    # to cover H-01-F1 (override succeeds even when default absent) & H-02-F1 (context warning).
    settings_lc = Settings(
        LLM_RUNTIME="llamacpp",
        LLM_BASE_URL="http://127.0.0.1:8081",
        LLM_CHAT_MODEL="absent-default-model",
        LLM_NUM_CTX=16384,
    )
    lc_adapter = LLMAdapter(settings_lc, transport=httpx.MockTransport(lc_handler))
    try:
        h_lc = await lc_adapter.check_llm_health(force=True, model=recorded_lc_model)
        assert h_lc.status == "ok"
        assert h_lc.model_name == recorded_lc_model
        assert h_lc.server_n_ctx == 8192
        assert lc_adapter.effective_num_ctx == 8192  # clamped from recorded /props
        # H-02-F1: server_n_ctx (8192) < LLM_NUM_CTX (16384) emits warning while keeping status=ok
        assert len(h_lc.warnings) == 1
        assert "8192" in h_lc.warnings[0] and "16384" in h_lc.warnings[0]
        assert "-c 16384 -np 1" in h_lc.warnings[0]

        # H-01-F2 policy (b): in single-model mode (1 model in /v1/models), an unmatched
        # model name (e.g. default Ollama-style LLM_CHAT_MODEL without -a) warns with status="ok"
        # rather than returning model_missing and wedging the breaker.
        h_lc_single_warn = await lc_adapter.check_llm_health(
            force=False, model="qwen3.5:35b-a3b-q8_0-ctx256k"
        )
        assert h_lc_single_warn.status == "ok"
        assert any(
            "-a 'qwen3.5:35b-a3b-q8_0-ctx256k'" in w and recorded_lc_model in w
            for w in h_lc_single_warn.warnings
        )

        p = _sample_prompt()
        rc = await lc_adapter.enrich(p.messages, model=recorded_lc_model)
        rw = await lc_adapter.enrich(p.messages, model=recorded_lc_model)
        assert rc.metrics.prompt_tokens == lc_cold["timings"]["prompt_n"]
        assert rw.metrics.prompt_tokens == lc_warm["timings"]["prompt_n"]
        assert lc_warm["timings"]["cache_n"] > 0
        assert (rw.metrics.prompt_eval_ms or 0) < (rc.metrics.prompt_eval_ms or 0)
        assert rc.output.tldr and rw.output.tldr
    finally:
        await lc_adapter.aclose()

    # H-01-F1 + H-01-F2 multi-model mode: when llama.cpp proxy serves >1 models, an unmatched
    # model still returns model_missing, while matching by effective override/alias succeeds.
    multi_models = {
        "object": "list",
        "data": [
            lc_models["data"][0],
            {"id": "second-model:7b", "aliases": ["second-alias"], "object": "model"},
        ],
    }

    def lc_multi_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json=lc_health)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json=multi_models)
        if req.url.path == "/props":
            return httpx.Response(200, json=lc_props)
        return httpx.Response(404)

    lc_multi = LLMAdapter(settings_lc, transport=httpx.MockTransport(lc_multi_handler))
    try:
        h_multi_ok = await lc_multi.check_llm_health(force=True, model="second-alias")
        assert h_multi_ok.status == "ok"
        h_multi_miss = await lc_multi.check_llm_health(force=False, model="missing-lc-override:7b")
        assert h_multi_miss.status == "model_missing"
        assert "missing-lc-override:7b" in (h_multi_miss.error or "")
    finally:
        await lc_multi.aclose()


@pytest.mark.asyncio
async def test_1d_t05_ollama_happy_path_keep_alive_and_unload() -> None:
    """Ollama happy path parses timings, sends keep_alive, and unload_models sends keep_alive: 0."""
    seen_requests: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else {}
        seen_requests.append((req.url.path, body, dict(req.headers)))
        if req.url.path == "/api/chat":
            return httpx.Response(200, json=_ollama_ok_body())
        return httpx.Response(404, text="not found")

    settings = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://host.docker.internal:11434",
        LLM_API_KEY="top-secret-key",
        LLM_KEEP_ALIVE="5m",
    )
    adapter = LLMAdapter(settings, transport=httpx.MockTransport(handler))
    try:
        p = _sample_prompt()
        res = await adapter.enrich(
            p.messages,
            estimated_prompt_tokens=p.estimated_prompt_tokens,
            estimated_system_tokens=p.estimated_system_tokens,
        )
        assert res.output.relevance_tier == 4
        assert res.metrics.prompt_tokens == 380
        assert res.metrics.completion_tokens == 120
        assert res.metrics.prompt_eval_ms == 1250
        assert res.metrics.generation_ms == 4000
        assert res.metrics.tokens_per_sec == pytest.approx(30.0)
        assert res.metrics.parse_retries == 0

        path, body, headers = seen_requests[0]
        assert path == "/api/chat"
        assert body["keep_alive"] == "5m"
        assert body["think"] is False
        assert body["stream"] is False
        assert body["options"]["num_ctx"] == 8192
        assert headers.get("authorization") == "Bearer top-secret-key"

        # unload_models sends keep_alive: 0 for each distinct model
        unload_res = await adapter.unload_models(["qwen3.5:35b-a3b-q8_0-ctx256k", "alt-model:7b"])
        assert unload_res.attempted is True
        assert len(unload_res.unloaded_models) == 2
        unload_bodies = [b for path_, b, _ in seen_requests[1:] if path_ == "/api/chat"]
        assert all(b["keep_alive"] == 0 and b["messages"] == [] for b in unload_bodies)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_1d_t05_thinking_fallback_vs_context_length_400() -> None:
    """Body-matched 400 retries once without think flag; context-length 400 raises immediately."""
    calls: list[dict[str, Any]] = []

    def think_fallback_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append(body)
        if "think" in body:
            return httpx.Response(400, json={"error": "unknown field: think"})
        return httpx.Response(
            200,
            json=_ollama_ok_body(f"<think>reasoning</think>\n{VALID_ENRICHMENT_JSON}"),
        )

    settings = Settings(LLM_RUNTIME="ollama", LLM_BASE_URL="http://127.0.0.1:11434")
    adapter = LLMAdapter(settings, transport=httpx.MockTransport(think_fallback_handler))
    try:
        p = _sample_prompt()
        res = await adapter.enrich(p.messages)
        assert res.output.relevance_tier == 4
        assert len(calls) == 2
        assert "think" in calls[0]
        assert "think" not in calls[1]
    finally:
        await adapter.aclose()

    ctx_calls = 0

    def ctx_handler(req: httpx.Request) -> httpx.Response:
        nonlocal ctx_calls
        ctx_calls += 1
        return httpx.Response(400, json={"error": "prompt exceeds context length n_ctx"})

    adapter2 = LLMAdapter(settings, transport=httpx.MockTransport(ctx_handler))
    try:
        with pytest.raises(LLMContextLengthError):
            await adapter2.enrich(_sample_prompt().messages)
        assert ctx_calls == 1
    finally:
        await adapter2.aclose()


@pytest.mark.asyncio
async def test_1d_t05_parse_retry_recovery_and_exhaustion() -> None:
    """Malformed JSON retries up to MAX_PARSE_RETRIES=2 without echoing raw output."""
    attempts_seen: list[list[dict[str, Any]]] = []

    def recovering_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        attempts_seen.append(body["messages"])
        if len(attempts_seen) == 1:
            return httpx.Response(
                200,
                json=_ollama_ok_body("BAD_RAW_OUTPUT_NEVER_ECHO", prompt_eval_count=380),
            )
        return httpx.Response(
            200,
            json=_ollama_ok_body(VALID_ENRICHMENT_JSON, prompt_eval_count=60),
        )

    settings = Settings(LLM_RUNTIME="ollama", LLM_BASE_URL="http://127.0.0.1:11434")
    adapter = LLMAdapter(settings, transport=httpx.MockTransport(recovering_handler))
    try:
        res = await adapter.enrich(_sample_prompt().messages)
        assert res.metrics.parse_retries == 1
        assert res.metrics.prompt_tokens == 440
        retry_msgs = attempts_seen[1]
        assert all("BAD_RAW_OUTPUT_NEVER_ECHO" not in m["content"] for m in retry_msgs)
    finally:
        await adapter.aclose()

    adapter2 = LLMAdapter(
        settings,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json=_ollama_ok_body("not json"))
        ),
    )
    try:
        with pytest.raises(EnrichmentParseError):
            await adapter2.enrich(_sample_prompt().messages)
    finally:
        await adapter2.aclose()


@pytest.mark.asyncio
async def test_1d_t05_warm_cache_and_context_truncation_w07_f1(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """W-07 & W-07-F1: Ollama warm-cache skips false drift; llama.cpp uses prompt_n + cache_n."""
    settings_ol = Settings(LLM_RUNTIME="ollama", LLM_BASE_URL="http://127.0.0.1:11434")
    p_long = _sample_prompt("word " * 800)

    # 1. Ollama warm KV-cache (low prompt_eval_count < 0.5 * est_sys) -> NO drift warning
    adapter_ol = LLMAdapter(
        settings_ol,
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json=_ollama_ok_body(prompt_eval_count=45))
        ),
    )
    try:
        with caplog.at_level("WARNING"):
            res = await adapter_ol.enrich(
                p_long.messages,
                estimated_prompt_tokens=p_long.estimated_prompt_tokens,
                estimated_system_tokens=p_long.estimated_system_tokens,
            )
        assert res.metrics.prompt_tokens == 45
        assert "llm_prompt_token_estimate_drift" not in caplog.text
    finally:
        await adapter_ol.aclose()

    # 2. Ollama silent context truncation -> LLMContextTruncatedError
    adapter_trunc = LLMAdapter(
        settings_ol,
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json=_ollama_ok_body(prompt_eval_count=7500))
        ),
    )
    try:
        with pytest.raises(LLMContextTruncatedError):
            await adapter_trunc.enrich(
                p_long.messages,
                estimated_prompt_tokens=p_long.estimated_prompt_tokens,
                estimated_system_tokens=p_long.estimated_system_tokens,
            )
    finally:
        await adapter_trunc.aclose()

    # 3. llama.cpp /props n_ctx clamp + warm cache (timings.prompt_n + cache_n)
    settings_lc = Settings(
        LLM_RUNTIME="llamacpp",
        LLM_BASE_URL="http://127.0.0.1:8081",
        LLM_NUM_CTX=16384,
    )

    def lc_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 4096}})
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3.5:35b-a3b-q8_0-ctx256k"}]})
        if req.url.path == "/v1/chat/completions":
            # prompt_n=50 + cache_n=3500 = 3550 >= (4096 - 1024 = 3072) -> LLMContextTruncatedError!
            return httpx.Response(200, json=_llamacpp_ok_body(prompt_n=50, cache_n=3500))
        return httpx.Response(404)

    adapter_lc = LLMAdapter(settings_lc, transport=httpx.MockTransport(lc_handler))
    try:
        health = await adapter_lc.check_llm_health(force=True)
        assert health.status == "ok"
        assert adapter_lc.effective_num_ctx == 4096
        with pytest.raises(LLMContextTruncatedError):
            await adapter_lc.enrich(p_long.messages)
    finally:
        await adapter_lc.aclose()

    # 4. llama.cpp happy warm cache stores prompt_n (not total) in prompt_tokens
    adapter_lc2 = LLMAdapter(
        settings_lc,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json=_llamacpp_ok_body(
                    prompt_n=60, cache_n=320, predicted_n=100, predicted_ms=2500.0
                ),
            )
        ),
    )
    try:
        res_lc = await adapter_lc2.enrich(p_long.messages)
        assert res_lc.metrics.prompt_tokens == 60
        assert res_lc.metrics.completion_tokens == 100
        assert res_lc.metrics.tokens_per_sec == pytest.approx(40.0)
        unload_lc = await adapter_lc2.unload_models(["any-model"])
        assert unload_lc.attempted is False
    finally:
        await adapter_lc2.aclose()


@pytest.mark.asyncio
async def test_1d_t05_error_hierarchy_size_cap_redirects_and_health() -> None:
    """Test >1 MiB cap, redirects, ConnectError/ReadTimeout/503/404/401/400 & health probe."""
    settings = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="qwen3.5",
        LLM_HEALTH_CACHE_SECONDS=60,
    )
    msgs = _sample_prompt().messages

    # 1. Oversized response (> 1 MiB) -> LLMResponseTooLargeError
    oversized = b"{" + (b"x" * (MAX_LLM_RESPONSE_BYTES + 1024)) + b"}"
    a_big = LLMAdapter(
        settings,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=oversized)),
    )
    try:
        with pytest.raises(LLMResponseTooLargeError):
            await a_big.enrich(msgs)
    finally:
        await a_big.aclose()

    # 2. HTTP 302 redirect refused -> LLMUnavailableError
    a_redir = LLMAdapter(
        settings,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={"location": "http://169.254.169.254/"})
        ),
    )
    try:
        with pytest.raises(LLMUnavailableError, match="redirect"):
            await a_redir.enrich(msgs)
    finally:
        await a_redir.aclose()

    # 3. Real httpx.ConnectError, ReadTimeout & 503 -> LLMUnavailableError
    for exc_to_raise in (httpx.ConnectError("refused"), httpx.ReadTimeout("slow")):

        def _raise(_r: httpx.Request, e: Exception = exc_to_raise) -> httpx.Response:
            raise e

        a_net = LLMAdapter(settings, transport=httpx.MockTransport(_raise))
        try:
            with pytest.raises(LLMUnavailableError):
                await a_net.enrich(msgs)
        finally:
            await a_net.aclose()

    a_503 = LLMAdapter(
        settings,
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, text="overloaded")),
    )
    try:
        with pytest.raises(LLMUnavailableError):
            await a_503.enrich(msgs)
    finally:
        await a_503.aclose()

    # 4. 404 -> LLMModelNotFoundError
    a_404 = LLMAdapter(
        settings,
        transport=httpx.MockTransport(lambda _r: httpx.Response(404, text="model not found")),
    )
    try:
        with pytest.raises(LLMModelNotFoundError):
            await a_404.enrich(msgs)
    finally:
        await a_404.aclose()

    # 5. 401/403 -> LLMAuthError
    for code in (401, 403):
        a_auth = LLMAdapter(
            settings,
            transport=httpx.MockTransport(lambda _r, c=code: httpx.Response(c, text="denied")),
        )
        try:
            with pytest.raises(LLMAuthError):
                await a_auth.enrich(msgs)
        finally:
            await a_auth.aclose()

    # 6. Non-context / non-thinking 400 -> LLMClientError with normalized signature
    a_400 = LLMAdapter(
        settings,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(400, json={"error": "invalid option foo=999"})
        ),
    )
    try:
        with pytest.raises(LLMClientError) as exc_info:
            await a_400.enrich(msgs)
        assert exc_info.value.signature[0] == 400
        assert "foo" in exc_info.value.signature[1]
    finally:
        await a_400.aclose()

    # 7. check_llm_health: :latest normalization + TTL cache + model_missing + unconfigured
    tag_calls = 0

    def health_handler(req: httpx.Request) -> httpx.Response:
        nonlocal tag_calls
        tag_calls += 1
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.5:latest"}]})
        return httpx.Response(404)

    a_health = LLMAdapter(settings, transport=httpx.MockTransport(health_handler))
    try:
        h1 = await a_health.check_llm_health()
        h2 = await a_health.check_llm_health()
        assert h1.status == "ok" and h2.status == "ok"
        assert tag_calls == 1
        await a_health.check_llm_health(force=True)
        assert tag_calls == 2
    finally:
        await a_health.aclose()

    a_missing = LLMAdapter(
        settings,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"models": [{"name": "other-model:7b"}]})
        ),
    )
    try:
        assert (await a_missing.check_llm_health(force=True)).status == "model_missing"
    finally:
        await a_missing.aclose()

    a_unconf = LLMAdapter(Settings(LLM_BASE_URL=""))
    try:
        hu = await a_unconf.check_llm_health()
        assert hu.status == "unconfigured" and hu.configured is False
        from smartrss.llm.adapter import LLMUnconfiguredError

        with pytest.raises(LLMUnconfiguredError):
            await a_unconf.enrich(msgs)
    finally:
        await a_unconf.aclose()

    # 8. Ollama /api/tags 401 & 500 + llama.cpp /health 503 + unload error + thinking 400 fallback
    for code in (401, 500):
        a_err_h = LLMAdapter(
            settings,
            transport=httpx.MockTransport(lambda _r, c=code: httpx.Response(c, text="err")),
        )
        try:
            assert (await a_err_h.check_llm_health(force=True)).status == "unreachable"
        finally:
            await a_err_h.aclose()

    a_unload_fail = LLMAdapter(
        settings,
        transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="boom")),
    )
    try:
        ur = await a_unload_fail.unload_models(["qwen3.5", "   ", "qwen3.5"])
        assert ur.attempted is True and "qwen3.5" in ur.errors
    finally:
        await a_unload_fail.aclose()

    settings_lc = Settings(LLM_RUNTIME="llamacpp", LLM_BASE_URL="http://127.0.0.1:8081")
    a_lc_down = LLMAdapter(
        settings_lc,
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, text="loading")),
    )
    try:
        assert (await a_lc_down.check_llm_health(force=True)).status == "unreachable"
    finally:
        await a_lc_down.aclose()

    lc_calls: list[dict[str, Any]] = []

    def lc_think_fallback(req: httpx.Request) -> httpx.Response:
        b = json.loads(req.content.decode("utf-8"))
        lc_calls.append(b)
        if "chat_template_kwargs" in b:
            return httpx.Response(400, json={"error": "unknown field chat_template_kwargs"})
        return httpx.Response(200, json=_llamacpp_ok_body())

    a_lc_fb = LLMAdapter(settings_lc, transport=httpx.MockTransport(lc_think_fallback))
    try:
        res_fb = await a_lc_fb.enrich(msgs)
        assert res_fb.output.relevance_tier == 4
        assert len(lc_calls) == 2 and "chat_template_kwargs" not in lc_calls[1]
    finally:
        await a_lc_fb.aclose()

    # 9. llama.cpp /props non-200 + timings fallback_tps + unload network error + invalid JSON body
    def lc_fallback_tps_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        if req.url.path == "/props":
            return httpx.Response(500, text="no props")
        if req.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": VALID_ENRICHMENT_JSON}}],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 0},
                    "timings": {"predicted_per_second": 42.5},
                },
            )
        return httpx.Response(404)

    a_lc_tps = LLMAdapter(settings_lc, transport=httpx.MockTransport(lc_fallback_tps_handler))
    try:
        h_lc = await a_lc_tps.check_llm_health(force=True)
        assert h_lc.status == "ok"
        r_tps = await a_lc_tps.enrich(msgs)
        assert r_tps.metrics.tokens_per_sec == pytest.approx(42.5)
    finally:
        await a_lc_tps.aclose()

    def _raise_conn(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    a_unload_net = LLMAdapter(settings, transport=httpx.MockTransport(_raise_conn))
    try:
        ur_net = await a_unload_net.unload_models(["qwen3.5"])
        assert ur_net.attempted is True and "qwen3.5" in ur_net.errors
        assert (await a_unload_net.check_llm_health(force=True)).status == "unreachable"
    finally:
        await a_unload_net.aclose()
