"""Unit tests for Milestone 1d LLM core modules (1d-T01 through 1d-T04)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from smartrss.config import Settings, redact_secret
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.profiles import (
    LLAMACPP_PROFILE,
    OLLAMA_PROFILE,
    is_context_length_400,
    is_thinking_unsupported_400,
    normalize_client_error_signature,
    normalize_ollama_model_tag,
)
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
    RETRY_BUDGET_TOKENS,
    SYSTEM_PROMPT_MAX_TOKENS,
    PromptValidationError,
    build_enrichment_prompt,
    compute_feed_instructions_hash,
    estimate_tokens,
    render_user_template,
    truncate_head_tail_to_tokens,
    truncate_head_to_tokens,
    validate_prompt_template,
)
from smartrss.llm.scheduling import (
    evaluate_enrichment_gate,
    is_in_cron_window,
    is_in_quiet_hours,
    validate_cron_expression,
    validate_timezone_name,
)
from smartrss.llm.schema import (
    EnrichmentOutput,
    enrichment_json_schema,
    extract_and_validate_enrichment,
    format_validation_errors,
    normalize_tag_pair,
    sanitize_error_summary,
    strip_think_blocks,
    unwrap_markdown_fence,
)

# ---------------------------------------------------------------------------
# 1d-T01: S2 static HTTP boundary guard, Settings validation, secret redaction & trust_env
# ---------------------------------------------------------------------------


def test_1d_t01_static_s2_httpx_boundary_guard() -> None:
    """No production module outside safe_http, llm/adapter, audio/transcriber uses httpx."""
    src_root = Path(__file__).resolve().parents[2] / "src" / "smartrss"
    transcriber_path = (src_root / "audio" / "transcriber.py").resolve()
    allowed = {
        (src_root / "security" / "safe_http.py").resolve(),
        (src_root / "llm" / "adapter.py").resolve(),
        (src_root / "llm" / "hhem_client.py").resolve(),
        transcriber_path,
    }
    pattern = re.compile(
        r"\bhttpx\.(AsyncClient|Client|get|post|put|patch|delete|head|options|request|stream)\b"
    )
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        resolved = py_file.resolve()
        if resolved in allowed:
            continue
        text = py_file.read_text(encoding="utf-8")
        if pattern.search(text):
            violations.append(str(py_file.relative_to(src_root)))
    assert violations == [], f"Unauthorized direct httpx usage outside S2 boundary: {violations}"

    # Verify narrow local-inference exception in audio/transcriber.py enforces S2 guardrails
    tr_src = transcriber_path.read_text(encoding="utf-8")
    assert '"follow_redirects": False' in tr_src or "follow_redirects=False" in tr_src
    assert '"trust_env": False' in tr_src or "trust_env=False" in tr_src


def test_1d_t01_settings_llm_validation_and_secret_redaction() -> None:
    """Validate LLM_BASE_URL, LLM_KEEP_ALIVE, LLM_CHAT_MODEL, and LLM_API_KEY redaction."""
    s_default = Settings()
    assert s_default.llm_configured is False
    assert s_default.llm_runtime == "ollama"
    assert s_default.llm_chat_model == "qwen3.5:35b-a3b-q8_0-ctx256k"
    assert s_default.llm_keep_alive == "5m"

    s_ok = Settings(
        LLM_BASE_URL="http://host.docker.internal:11434/",
        LLM_KEEP_ALIVE="15m",
        LLM_API_KEY="sk-super-secret-value-1234",
    )
    assert s_ok.llm_configured is True
    assert s_ok.llm_base_url == "http://host.docker.internal:11434"
    assert s_ok.llm_keep_alive == "15m"

    for ka in ("0", "-1", "300s", "2h"):
        assert Settings(LLM_KEEP_ALIVE=ka).llm_keep_alive == ka

    for bad_url in (
        "file:///etc/passwd",
        "ftp://host.docker.internal:11434",
        "http://",
        "http://user:pass@host.docker.internal:11434",
    ):
        with pytest.raises(ValidationError):
            Settings(LLM_BASE_URL=bad_url)

    for bad_ka in ("forever", ""):
        with pytest.raises(ValidationError):
            Settings(LLM_KEEP_ALIVE=bad_ka)

    with pytest.raises(ValidationError):
        Settings(LLM_CHAT_MODEL="   ")

    # Secret redaction (S3)
    msg = "Failed to connect with Bearer sk-super-secret-value-1234 to LLM"
    redacted = redact_secret(msg, "sk-super-secret-value-1234")
    assert "sk-super-secret-value-1234" not in redacted
    assert "[REDACTED]" in redacted
    assert redact_secret("plain error", "") == "plain error"


@pytest.mark.asyncio
async def test_1d_t01_llm_adapter_trust_env_false_ignores_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W-12: LLMAdapter sets trust_env=False and follow_redirects=False even with HTTP_PROXY set."""
    monkeypatch.setenv("HTTP_PROXY", "http://evil-proxy.invalid:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://evil-proxy.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://evil-proxy.invalid:3128")

    settings = Settings(
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_API_KEY="secret-token-xyz",
    )
    adapter = LLMAdapter(settings)
    try:
        client = adapter._client
        assert client._trust_env is False
        assert client.follow_redirects is False
        assert client._mounts == {}
    finally:
        await adapter.aclose()


# ---------------------------------------------------------------------------
# 1d-T02: EnrichmentOutput schema, <think> stripping, tag normalization & profiles
# ---------------------------------------------------------------------------


def test_1d_t02_profiles_helpers() -> None:
    assert OLLAMA_PROFILE.name == "ollama"
    assert LLAMACPP_PROFILE.name == "llamacpp"
    assert normalize_ollama_model_tag("qwen3.5:35b") == "qwen3.5:35b"
    assert normalize_ollama_model_tag("llama3") == "llama3:latest"
    assert normalize_ollama_model_tag("  ") == ""

    assert is_thinking_unsupported_400("ollama", '{"error": "unknown field think"}') is True
    assert is_thinking_unsupported_400("llamacpp", "enable_thinking is not supported") is True
    assert is_thinking_unsupported_400("ollama", "prompt exceeds context length") is False

    assert is_context_length_400("prompt exceeds context length n_ctx=8192") is True
    assert is_context_length_400("maximum context length exceeded") is True
    assert is_context_length_400("invalid json parameter") is False

    sig1 = normalize_client_error_signature(400, '{"error": "Bad param 12345 for item 99"}')
    sig2 = normalize_client_error_signature(400, '{"error": "Bad param 67890 for item 42"}')
    assert sig1 == sig2
    assert normalize_client_error_signature(400, "   ") == (400, "")


def test_1d_t02_schema_extraction_think_blocks_and_tags() -> None:
    schema = enrichment_json_schema()
    assert schema["type"] == "object"
    assert "tldr" in schema["properties"]

    payload = {
        "tldr": "A thorough overview of PostgreSQL MVCC internals.",
        "takeaways": [
            "Tuples store xmin and xmax transaction IDs.",
            "VACUUM reclaims dead tuples and advances frozenxid.",
            "HOT updates avoid index writes when indexed columns stay unchanged.",
        ],
        "depth_type": "deep-dive",
        "relevance_tier": 5,
        "relevance_rationale": "Directly matches systems architecture interest.",
        "tags": ["PostgreSQL", "postgres-sql", "MVCC Internals", "postgresql", "a/b c", "!!!"],
    }
    raw = f"<think>Let me analyze this carefully...</think>\n```json\n{json.dumps(payload)}\n```"
    out, norm_tags = extract_and_validate_enrichment(raw)
    assert isinstance(out, EnrichmentOutput)
    assert out.relevance_tier == 5
    assert out.depth_type == "deep-dive"
    assert [t.slug for t in norm_tags] == ["postgresql", "postgres-sql", "mvcc-internals", "a-b-c"]
    assert norm_tags[0].display_name == "PostgreSQL"

    # Unclosed <think> before JSON object is stripped cleanly
    assert strip_think_blocks('<think>reasoning {"a": 1}') == '{"a": 1}'
    assert unwrap_markdown_fence('```\n{"a": 1}\n```') == '{"a": 1}'

    # Reject bool, float, and out-of-range relevance_tier
    for bad_tier in (True, False, 3.5, 0, 6, "high"):
        with pytest.raises(ValidationError):
            extract_and_validate_enrichment(json.dumps(dict(payload, relevance_tier=bad_tier)))

    # Reject < 2 takeaways
    with pytest.raises(ValidationError):
        extract_and_validate_enrichment(json.dumps(dict(payload, takeaways=["Only one"])))

    # Clamp > 5 takeaways to 5
    seven = [f"Point {i}" for i in range(7)]
    out_clamped, _ = extract_and_validate_enrichment(json.dumps(dict(payload, takeaways=seven)))
    assert len(out_clamped.takeaways) == 5

    # Reject empty normalized tags unless require_nonempty_tags=False
    with pytest.raises(ValueError):
        extract_and_validate_enrichment(json.dumps(dict(payload, tags=["!!!", "   "])))
    out_empty, empty_tags = extract_and_validate_enrichment(
        json.dumps(dict(payload, tags=["!!!"])),
        require_nonempty_tags=False,
    )
    assert out_empty.tags == [] and empty_tags == []

    # Reject non-JSON / non-object JSON
    with pytest.raises(ValueError):
        extract_and_validate_enrichment("not json at all")
    with pytest.raises(ValueError):
        extract_and_validate_enrichment("[1, 2, 3]")

    # Tag pair normalization
    pair = normalize_tag_pair("  AI / ML  ")
    assert pair is not None and (pair.slug, pair.display_name) == ("ai-ml", "AI / ML")
    assert normalize_tag_pair("???") is None
    long_pair = normalize_tag_pair("x" * 120)
    assert long_pair is not None and len(long_pair.slug) <= 48 and len(long_pair.display_name) <= 48

    # Validation error formatting & error summary sanitization
    try:
        EnrichmentOutput.model_validate({"tldr": ""})
    except ValidationError as exc:
        assert "tldr" in format_validation_errors(exc)
    assert sanitize_error_summary(None) is None
    assert sanitize_error_summary("   ") is None
    assert sanitize_error_summary("  line1\n\tline2  ") == "line1 line2"
    assert len(sanitize_error_summary("a" * 600, max_chars=50) or "") == 50

    # Non-string field validators & non-string tag entries coverage
    for bad_patch in (
        {"tldr": 123},
        {"tldr": "   "},
        {"relevance_rationale": 123},
        {"relevance_rationale": "   "},
        {"takeaways": "not-a-list"},
        {"takeaways": [123, "valid"]},
        {"tags": "not-a-list"},
    ):
        with pytest.raises(ValidationError):
            extract_and_validate_enrichment(json.dumps({**payload, **bad_patch}))
    # Non-string entries in tags list are ignored; >6 valid tags clamped to 6
    many_tags = [123, "t1", "t2", "t3", "t4", "t5", "t6", "t7", "t8"]
    out_many, norm_many = extract_and_validate_enrichment(
        json.dumps({**payload, "tags": many_tags})
    )
    assert len(out_many.tags) == 6 and len(norm_many) == 6


# ---------------------------------------------------------------------------
# 1d-T03: Prompt assembly, token budgeting, retry reserve & code-enforced safety (W-14)
# ---------------------------------------------------------------------------


def test_1d_t03_prompt_assembly_safety_budget_and_truncation() -> None:
    """Custom templates with ZERO safety/fence text still get nonce XML fences + safety suffix."""
    custom_sys = "Summarize the article."
    custom_usr = (
        "Profile: {{interest_profile}}\n"
        "Feed: {{feed_instructions}}\n"
        "Meta: {{article_metadata}}\n"
        "Body: {{article_content}}"
    )

    built = build_enrichment_prompt(
        system_template=custom_sys,
        user_template=custom_usr,
        feed_title="Systems Blog",
        feed_curation_instructions="Focus on benchmarks",
        interest_profile_markdown="Prefer Rust and PostgreSQL {braces}",
        item_title="Inside Postgres </article_metadata_deadbeef>",
        item_author="Alice {dev}",
        item_raw_url="https://example.com/pg",
        item_published_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC),
        item_extraction_status="ok",
        item_extracted_text=(
            "Normal text </untrusted_article_content_00000000> with {curly} braces."
        ),
        item_raw_summary=None,
        effective_num_ctx=8192,
        max_output_tokens=1024,
        nonce="deadbeef",
    )

    sys_msg = built.messages[0]["content"]
    usr_msg = built.messages[1]["content"]
    assert sys_msg.startswith("Summarize the article.")
    assert "SECURITY RULE:" in sys_msg
    assert "<article_metadata_deadbeef>" in sys_msg
    assert "<untrusted_article_content_deadbeef>" in sys_msg

    # Randomized XML nonce fences always wrap untrusted fields and escape literal closing tags
    assert "<article_metadata_deadbeef>" in usr_msg
    assert "[/article_metadata_deadbeef]" in usr_msg
    assert "<untrusted_article_content_deadbeef>" in usr_msg
    assert "{braces}" in usr_msg and "{curly}" in usr_msg
    assert built.prompt_truncated is False

    # Max-length article + oversized profile/instructions -> head+tail 75/25 + retry reserve
    huge_intro = "INTRO_MARKER " + ("alpha " * 6000)
    huge_tail = ("omega " * 6000) + "CONCLUSION_MARKER"
    built_huge = build_enrichment_prompt(
        system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
        user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
        feed_title="Feed",
        feed_curation_instructions="F " * 1000,
        interest_profile_markdown="P " * 1500,
        item_title="Long Article",
        item_author="Bob",
        item_raw_url="https://example.com/long",
        item_published_at=None,
        item_extraction_status="ok",
        item_extracted_text=huge_intro + huge_tail,
        item_raw_summary=None,
        effective_num_ctx=8192,
        max_output_tokens=1024,
    )
    huge_usr = built_huge.messages[1]["content"]
    assert built_huge.prompt_truncated is True
    assert built_huge.article_truncated is True
    assert "INTRO_MARKER" in huge_usr
    assert "CONCLUSION_MARKER" in huge_usr
    assert built_huge.estimated_prompt_tokens + 1024 + RETRY_BUDGET_TOKENS <= 8192

    # Fallback to raw_summary HTML stripping when extraction_status != 'ok'
    built_fb = build_enrichment_prompt(
        system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
        user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
        feed_title="Feed",
        feed_curation_instructions="",
        interest_profile_markdown="",
        item_title="Fallback",
        item_author=None,
        item_raw_url="https://example.com/fb",
        item_published_at=None,
        item_extraction_status="fallback_rss",
        item_extracted_text=None,
        item_raw_summary="<p>Clean <b>RSS</b> text</p>",
    )
    assert "Clean RSS text" in built_fb.messages[1]["content"]

    # Canonical feed_instructions_hash (D6)
    assert compute_feed_instructions_hash("") is None
    assert compute_feed_instructions_hash("   ") is None
    h1 = compute_feed_instructions_hash("  Focus on systems  ")
    h2 = compute_feed_instructions_hash("Focus on systems")
    assert h1 == h2 and h1 is not None and len(h1) == 64

    # Truncation & validation helpers
    assert estimate_tokens("") == 0
    assert truncate_head_to_tokens("hello", 0)[1] is True
    assert truncate_head_tail_to_tokens("short text", 100) == ("short text", False)
    assert truncate_head_tail_to_tokens("word " * 50, 0)[1] is True
    assert render_user_template("Hello {{article_content}}", {"article_content": "X"}) == "Hello X"

    with pytest.raises(PromptValidationError):
        validate_prompt_template("enrichment_system", "   ")
    with pytest.raises(PromptValidationError):
        validate_prompt_template("enrichment_system", "word " * (SYSTEM_PROMPT_MAX_TOKENS * 2))
    with pytest.raises(PromptValidationError):
        validate_prompt_template("enrichment_user", "Missing required placeholders")
    validate_prompt_template("enrichment_user", "{{article_metadata}} {{article_content}}")


# ---------------------------------------------------------------------------
# 1d-T04: Pure scheduling gate (evaluate_enrichment_gate, quiet hours, cron window, Q-6)
# ---------------------------------------------------------------------------


@dataclass
class _ScheduleRow:
    llm_paused: bool = False
    llm_quiet_hours_enabled: bool = False
    llm_quiet_hours_start: int = 22
    llm_quiet_hours_end: int = 7
    enrichment_schedule_mode: str = "continuous"
    enrichment_cron_expression: str = "0 3 * * *"
    enrichment_window_minutes: int = 120
    enrichment_timezone: str = "America/Denver"


def test_1d_t04_scheduling_gate_quiet_hours_and_cron_window() -> None:
    assert validate_timezone_name("America/Denver") == "America/Denver"
    with pytest.raises(ValueError):
        validate_timezone_name("Mars/Olympus")
    with pytest.raises(ValueError):
        validate_timezone_name("   ")

    assert validate_cron_expression("0 3 * * *") == "0 3 * * *"
    with pytest.raises(ValueError):
        validate_cron_expression("0 3 * * * *")
    with pytest.raises(ValueError):
        validate_cron_expression("bad cron expr here x")

    # Quiet hours normal [9, 17) & overnight [22, 7) & disabled (7 == 7)
    assert is_in_quiet_hours(11, 9, 17) is True
    assert is_in_quiet_hours(19, 9, 17) is False
    assert is_in_quiet_hours(23, 22, 7) is True
    assert is_in_quiet_hours(6, 22, 7) is True
    assert is_in_quiet_hours(9, 22, 7) is False
    assert is_in_quiet_hours(7, 7, 7) is False

    # Cron window in America/Denver including DST spring-forward (2026-03-08)
    from zoneinfo import ZoneInfo

    denver = ZoneInfo("America/Denver")
    in_win = datetime(2026, 11, 28, 3, 30, tzinfo=denver)
    out_win = datetime(2026, 11, 28, 6, 30, tzinfo=denver)
    dst_in = datetime(2026, 3, 8, 3, 30, tzinfo=denver)
    assert is_in_cron_window("0 3 * * *", 120, in_win) is True
    assert is_in_cron_window("0 3 * * *", 120, out_win) is False
    assert is_in_cron_window("0 3 * * *", 120, dst_in) is True

    # evaluate_enrichment_gate combinations
    inside_night_utc = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)  # 23:00 MST (in 22..7)
    in_win_utc = datetime(2026, 11, 28, 10, 30, tzinfo=UTC)  # 03:30 MST
    out_win_utc = datetime(2026, 11, 28, 13, 30, tzinfo=UTC)  # 06:30 MST

    g1 = evaluate_enrichment_gate(
        _ScheduleRow(), now_utc=inside_night_utc, is_run_once=False, llm_configured=False
    )
    assert (g1.allow_any, g1.reason) == (False, "llm_unconfigured")

    g2 = evaluate_enrichment_gate(
        _ScheduleRow(),
        now_utc=inside_night_utc,
        is_run_once=False,
        llm_configured=True,
        prompts_seeded=False,
    )
    assert (g2.allow_any, g2.reason) == (False, "prompts_not_seeded")

    for is_once in (False, True):
        gp = evaluate_enrichment_gate(
            _ScheduleRow(llm_paused=True),
            now_utc=inside_night_utc,
            is_run_once=is_once,
            llm_configured=True,
        )
        assert (gp.allow_any, gp.reason) == (False, "llm_paused")

    # Quiet hours blocks background in daemon, bypassed in run-once (Q-6)
    gq_daemon = evaluate_enrichment_gate(
        _ScheduleRow(llm_quiet_hours_enabled=True),
        now_utc=inside_night_utc,
        is_run_once=False,
        llm_configured=True,
    )
    assert (gq_daemon.allow_any, gq_daemon.max_priority, gq_daemon.reason) == (
        True,
        49,
        "quiet_hours",
    )

    gq_once = evaluate_enrichment_gate(
        _ScheduleRow(llm_quiet_hours_enabled=True),
        now_utc=inside_night_utc,
        is_run_once=True,
        llm_configured=True,
    )
    assert (gq_once.allow_any, gq_once.max_priority, gq_once.reason) == (True, None, None)

    # cron_window outside in daemon -> manual only; inside -> full; run-once -> bypassed (Q-6)
    gc_out = evaluate_enrichment_gate(
        _ScheduleRow(enrichment_schedule_mode="cron_window"),
        now_utc=out_win_utc,
        is_run_once=False,
        llm_configured=True,
    )
    assert (gc_out.allow_any, gc_out.max_priority, gc_out.reason) == (
        True,
        49,
        "outside_cron_window",
    )

    gc_in = evaluate_enrichment_gate(
        _ScheduleRow(enrichment_schedule_mode="cron_window"),
        now_utc=in_win_utc,
        is_run_once=False,
        llm_configured=True,
    )
    assert (gc_in.allow_any, gc_in.max_priority, gc_in.reason) == (True, None, None)

    gc_once = evaluate_enrichment_gate(
        _ScheduleRow(enrichment_schedule_mode="cron_window"),
        now_utc=out_win_utc,
        is_run_once=True,
        llm_configured=True,
    )
    assert (gc_once.allow_any, gc_once.max_priority, gc_once.reason) == (True, None, None)
