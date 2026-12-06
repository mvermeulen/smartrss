"""Regression tests for Milestone 1k implementation review findings (MI-01..MI-13)."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.integration.test_1k_model_settings import (
    _default_test_tags,
    _make_ollama_tags_response,
    _pair_client,
)
from typer.testing import CliRunner

from smartrss.api.app import create_app
from smartrss.cli import app as cli_app
from smartrss.config import Settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    InterestProfile,
    Item,
    ItemEnrichment,
    Job,
    LlmConfigAudit,
)
from smartrss.db.sync_log import (
    APP_SETTINGS_ENTITY_ID,
    INTEREST_PROFILE_ENTITY_ID,
    SyncEvent,
    sync_log,
)
from smartrss.domain.evaluation import (
    DigestEvalCase,
    DigestEvalDataset,
    EvalBaselineSnapshot,
    EvalCase,
    EvalDataset,
)
from smartrss.jobs.queue import enqueue_job
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.config_service import (
    LLMConfigConcurrentChangeError,
    apply_llm_config_change,
    revert_llm_config_change,
)
from smartrss.llm.eval_runner import EvalRunner
from smartrss.worker.llm_slot import run_llm_daemon_loop, run_llm_once_slot

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = REPO_ROOT / "backend" / "tests" / "fixtures" / "llm"


# ---------------------------------------------------------------------------
# MI-01: eval run & eval digest-run use Level-2 num_ctx and thinking_mode
# ---------------------------------------------------------------------------


async def test_mi01_eval_runner_and_cli_use_level2_num_ctx_and_thinking_mode(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MI-01: Enrichment & digest eval use Level-2 num_ctx, catalog thinking_mode & scaled batch."""
    async with session_factory() as s:
        row = await s.get(AppSettings, 1)
        assert row is not None
        row.llm_chat_model = "gpt-oss:20b"  # catalog thinking_mode == "think_low"
        row.llm_num_ctx = 32768
        await sync_log.record(s, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")])
        await s.commit()

    captured_enrich_payloads: list[dict[str, Any]] = []
    captured_digest_payloads: list[dict[str, Any]] = []

    def _ollama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/chat":
            body = json.loads(req.content.decode("utf-8"))
            sys_msg = body["messages"][0]["content"]
            if "entries" in sys_msg and "E1" in body["messages"][1]["content"]:
                captured_digest_payloads.append(body)
                # Parse all E<n> markers from user prompt
                user_msg = body["messages"][1]["content"]
                eids = [f"E{i}" for i in range(1, 40) if f"[E{i}]" in user_msg]
                content = json.dumps(
                    {
                        "entries": [
                            {"id": eid, "gist": "Summary gist.", "tier": 4, "why": "Relevant."}
                            for eid in eids
                        ]
                    }
                )
            else:
                captured_enrich_payloads.append(body)
                content = json.dumps(
                    {
                        "tldr": "Long article evaluated at 32K.",
                        "takeaways": ["Point 1", "Point 2"],
                        "depth_type": "deep-dive",
                        "tags": ["systems"],
                        "relevance_tier": 4,
                        "relevance_rationale": "Strong match.",
                    }
                )
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "message": {"role": "assistant", "content": content},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 600,
                    "eval_count": 80,
                },
            )
        return httpx.Response(404)

    # Path A: CLI `smartrss eval run` reads Level-2 app_settings (gpt-oss:20b @ 32768)
    long_article = ("Detailed systems engineering paragraph with unique context. " * 1400).strip()
    feed_id = uuid.uuid4()
    item_id = uuid.uuid4()
    eval_ds = EvalDataset(
        schema_version="1g-eval-v1",
        exported_at=datetime.now(UTC),
        source="fixture",
        cases=[
            EvalCase(
                item_id=item_id,
                feed_id=feed_id,
                feed_title="Kernel Weekly",
                title="Deep Systems Article",
                raw_url="https://example.com/deep",
                canonical_url="https://example.com/deep",
                extraction_status="ok",
                extracted_text=long_article,
                raw_summary="Short summary",
                label="thumbs_up",
                feedback_effective_ts=datetime.now(UTC),
                baseline_snapshot=EvalBaselineSnapshot(relevance_tier=3),
            )
        ],
    )
    ds_path = tmp_path / "eval_ds.json"
    ds_path.write_text(eval_ds.model_dump_json(), encoding="utf-8")

    cfg = Settings(
        DATABASE_URL=str(db_engine.url.render_as_string(hide_password=False)),
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="mistral-small:24b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
    )

    def _make_adapter(settings: Settings, **_kw: Any) -> LLMAdapter:
        return LLMAdapter(settings, transport=httpx.MockTransport(_ollama_handler))

    runner = CliRunner()
    with (
        patch("smartrss.cli.get_settings", return_value=cfg),
        patch("smartrss.cli.LLMAdapter", side_effect=_make_adapter),
    ):
        res_enrich = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            ["eval", "run", "--dataset", str(ds_path), "--calibration-mode", "off", "--json"],
        )
    assert res_enrich.exit_code == 0, res_enrich.output
    assert len(captured_enrich_payloads) == 1
    ep = captured_enrich_payloads[0]
    assert ep["model"] == "gpt-oss:20b"
    assert ep["options"]["num_ctx"] == 32768
    assert ep["think"] == "low"
    # At 32,768 ctx, article budget is 15,200 tokens (>> 3,800 at 8K), so far more text is sent
    assert len(ep["messages"][1]["content"]) > 20_000

    # Path B: CLI `smartrss eval digest-run` with 20 rated entries -> batch size > 12 (30 @ 32K)
    digest_item_id = uuid.uuid4()
    digest_cases = [
        DigestEvalCase(
            item_id=digest_item_id,
            feed_id=feed_id,
            feed_title="Podcast Feed",
            item_title="Episode 42",
            entry_id=f"entry-{i}",
            section="News",
            headline=f"Story headline {i}",
            source_excerpt=f"Brief note {i}",
            transcript_window=f"Transcript discussion about topic {i}. " * 8,
            owner_tier=4,
        )
        for i in range(1, 21)
    ]
    dig_ds = DigestEvalDataset(
        schema_version="1i-digest-eval-v1",
        exported_at=datetime.now(UTC),
        source="fixture",
        cases=digest_cases,
    )
    dig_path = tmp_path / "digest_ds.json"
    dig_path.write_text(dig_ds.model_dump_json(), encoding="utf-8")

    with (
        patch("smartrss.cli.get_settings", return_value=cfg),
        patch("smartrss.cli.LLMAdapter", side_effect=_make_adapter),
    ):
        res_dig = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            ["eval", "digest-run", "--dataset", str(dig_path), "--json"],
        )
    assert res_dig.exit_code == 0, res_dig.output
    # Headline pass: 20 entries fit in 1 batch at 32K (batch size = 30 > 12)
    assert captured_digest_payloads, "expected digest eval chat calls"
    first_dig = captured_digest_payloads[0]
    assert first_dig["model"] == "gpt-oss:20b"
    assert first_dig["options"]["num_ctx"] == 32768
    assert first_dig["think"] == "low"
    # Verify > 12 entries packed into the single headline batch (E1..E20 all present)
    assert "[E20]" in first_dig["messages"][1]["content"]

    # Direct EvalRunner.run_digest_eval also respects explicit effective_num_ctx & thinking_mode
    captured_digest_payloads.clear()
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_ollama_handler))
    try:
        ev = EvalRunner(adapter, settings=cfg)
        rep = await ev.run_digest_eval(
            dig_ds,
            model_name="gpt-oss:20b",
            effective_num_ctx=32768,
            thinking_mode="think_low",
        )
        assert rep.completed is True
        assert captured_digest_payloads[0]["options"]["num_ctx"] == 32768
        assert captured_digest_payloads[0]["think"] == "low"
        assert "[E20]" in captured_digest_payloads[0]["messages"][1]["content"]
    finally:
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-02: llama.cpp single-model write & revert parity with health probe (H-01-F2)
# ---------------------------------------------------------------------------


async def test_mi02_llamacpp_single_model_write_and_revert_parity(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MI-02: Single-model llama-server accepts context PATCH & revert; multi-model rejects 422."""
    models_fixture = json.loads(
        await asyncio.to_thread(
            (FIXTURES_DIR / "llamacpp_models.json").read_text,
            encoding="utf-8",
        )
    )
    props_fixture = json.loads(
        await asyncio.to_thread(
            (FIXTURES_DIR / "llamacpp_props.json").read_text,
            encoding="utf-8",
        )
    )
    blob_id = models_fixture["data"][0]["id"]
    multi_mode = False

    def _llama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/props":
            return httpx.Response(200, json=props_fixture)
        if req.url.path == "/v1/models":
            if multi_mode:
                second = dict(models_fixture["data"][0])
                second["id"] = "/models/other-second-model.gguf"
                return httpx.Response(200, json={"data": [models_fixture["data"][0], second]})
            return httpx.Response(200, json=models_fixture)
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="llamacpp",
        LLM_BASE_URL="http://127.0.0.1:8081",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_llama_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        # 1. Context-only PATCH under default LLM_CHAT_MODEL succeeds even though /v1/models
        # reports an Ollama blob path!
        r_ctx = await client.patch("/api/v1/llm/config", json={"num_ctx": 4096})
        assert r_ctx.status_code == 200, r_ctx.text
        assert r_ctx.json()["effective_config"]["num_ctx"] == 4096

        # 2. Selecting the blob-path id (fit unknown -> confirm_fit=true) succeeds
        r_blob = await client.patch(
            "/api/v1/llm/config",
            json={"chat_model": blob_id, "num_ctx": 8192, "confirm_fit": True},
        )
        assert r_blob.status_code == 200, r_blob.text
        assert r_blob.json()["effective_config"]["chat_model"] == blob_id

        # 3. Revert back to previous (NULL -> env LLM_CHAT_MODEL @ 4096) returns 200!
        r_rev = await client.post("/api/v1/llm/config/revert", json={"confirm_fit": True})
        assert r_rev.status_code == 200, r_rev.text
        assert r_rev.json()["effective_config"]["chat_model"] == "qwen3.5:35b-a3b-q8_0-ctx256k"
        assert r_rev.json()["effective_config"]["num_ctx"] == 4096

        # 4. Multi-model llama-server still strictly rejects unknown model names with 422!
        multi_mode = True
        r_multi_rej = await client.patch(
            "/api/v1/llm/config",
            json={"chat_model": "nonexistent:99b", "num_ctx": 4096},
        )
        assert r_multi_rej.status_code == 422
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-03: Unload precedes first chat call when config changes between top read & claim
# ---------------------------------------------------------------------------


async def test_mi03_slot_unloads_previous_model_when_config_changes_before_claim(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MI-03: Config change between top-of-loop read & claim still unloads prev model first."""
    events_log: list[tuple[str, str, int]] = []
    job_count = 0
    hook_calls = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal job_count
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(_default_test_tags()))
        if req.url.path == "/api/chat":
            body = json.loads(req.content.decode("utf-8"))
            if body.get("keep_alive") == 0 and body.get("messages") == []:
                events_log.append(("unload", body["model"], 0))
                return httpx.Response(200, json={"done": True})
            job_count += 1
            events_log.append(("chat", body["model"], body["options"]["num_ctx"]))
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "tldr": f"Item {job_count}",
                                "takeaways": ["A", "B"],
                                "depth_type": "news-brief",
                                "tags": ["tech"],
                                "relevance_tier": 3,
                                "relevance_rationale": "Ok",
                            }
                        ),
                    },
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 100,
                    "eval_count": 30,
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="mistral-small:24b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
        LLM_EMBED_MODEL="",
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))

    now = datetime.now(UTC)
    feed_id = uuid.uuid4()
    item1_id = uuid.uuid4()
    item2_id = uuid.uuid4()
    async with session_factory() as s:
        s.add(Feed(id=feed_id, title="F", feed_url="https://ex.test/mi03.xml", status="active"))
        s.add_all(
            [
                Item(
                    id=item1_id,
                    feed_id=feed_id,
                    guid="mi03-1",
                    title="Job 1",
                    raw_url="https://ex.test/mi03-1",
                    canonical_url="https://ex.test/mi03-1",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                    extraction_status="ok",
                    extracted_text="Article 1 body. " * 20,
                ),
                Item(
                    id=item2_id,
                    feed_id=feed_id,
                    guid="mi03-2",
                    title="Job 2",
                    raw_url="https://ex.test/mi03-2",
                    canonical_url="https://ex.test/mi03-2",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                    extraction_status="ok",
                    extracted_text="Article 2 body. " * 20,
                ),
            ]
        )
        await sync_log.record(
            s,
            [
                SyncEvent("feed", feed_id, "upsert"),
                SyncEvent("item", item1_id, "upsert"),
                SyncEvent("item", item2_id, "upsert"),
            ],
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item1_id}",
            feed_id=feed_id,
            item_id=item1_id,
            priority=10,
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item2_id}",
            feed_id=feed_id,
            item_id=item2_id,
            priority=20,
        )
        await s.commit()

    stop = asyncio.Event()

    async def _before_claim() -> None:
        nonlocal hook_calls
        hook_calls += 1
        # On iteration 2 (after top-of-loop read already saw mistral-small:24b!),
        # commit the config switch right before claim_next_job!
        if hook_calls == 2:
            async with session_factory() as patch_s:
                await apply_llm_config_change(
                    patch_s,
                    adapter,
                    cfg,
                    chat_model="gemma4:26b",
                    set_chat_model=True,
                    num_ctx=32768,
                    set_num_ctx=True,
                    actor_type="api",
                )

    daemon_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter,
            worker_id="mi03-worker",
            stop=stop,
            settings=cfg,
            idle_poll_seconds=0.05,
            before_claim_hook=_before_claim,
        )
    )
    try:
        for _ in range(100):
            if job_count >= 2:
                break
            await asyncio.sleep(0.05)
        assert job_count == 2
        assert events_log == [
            ("chat", "mistral-small:24b", 8192),
            ("unload", "mistral-small:24b", 0),
            ("chat", "gemma4:26b", 32768),
        ]
    finally:
        stop.set()
        await asyncio.wait_for(daemon_task, timeout=5.0)
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-05: Reject num_ctx values too small for active enrichment prompts
# ---------------------------------------------------------------------------


async def test_mi05_rejects_num_ctx_below_active_prompt_floor(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MI-05: PATCH num_ctx=2048 rejected with 422 naming min workable value; 4096 accepted."""

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(_default_test_tags()))
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="gemma4:26b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        # Default prompts fail at num_ctx=2048 -> 422 naming minimum workable num_ctx
        r_2048 = await client.patch("/api/v1/llm/config", json={"num_ctx": 2048})
        assert r_2048.status_code == 422
        msg = r_2048.json()["detail"]["message"]
        assert "minimum workable num_ctx" in msg

        # 4096 works with default prompts -> 200
        r_4096 = await client.patch("/api/v1/llm/config", json={"num_ctx": 4096})
        assert r_4096.status_code == 200
        assert r_4096.json()["effective_config"]["num_ctx"] == 4096

        # 3072 works with empty profile, then fails once a full 1K-token InterestProfile is active!
        r_3072_ok = await client.patch("/api/v1/llm/config", json={"num_ctx": 3072})
        assert r_3072_ok.status_code == 200
        assert r_3072_ok.json()["effective_config"]["num_ctx"] == 3072

        # Large active InterestProfile raises the minimum floor above 3072
        async with session_factory() as s:
            existing_profiles = list(
                (
                    await s.execute(
                        sa.select(InterestProfile).where(InterestProfile.is_active.is_(True))
                    )
                )
                .scalars()
                .all()
            )
            for ep in existing_profiles:
                ep.is_active = False
            new_ip_id = uuid.uuid4()
            s.add(
                InterestProfile(
                    id=new_ip_id,
                    version=99,
                    profile_markdown=(
                        "# Deep Topic Interest\n- " + ("distributed consensus " * 600)
                    ),
                    is_active=True,
                )
            )
            await sync_log.record(
                s, [SyncEvent("interest_profile", INTEREST_PROFILE_ENTITY_ID, "upsert")]
            )
            await s.commit()

        r_large_rej = await client.patch("/api/v1/llm/config", json={"num_ctx": 3072})
        assert r_large_rej.status_code == 422
        assert "minimum workable num_ctx" in r_large_rej.json()["detail"]["message"]

        r_large_ok = await client.patch("/api/v1/llm/config", json={"num_ctx": 4096})
        assert r_large_ok.status_code == 200
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-06 & MI-13 & MI-04 backend: llama.cpp server_n_ctx clamp & batched SQL pagination
# ---------------------------------------------------------------------------


async def test_mi06_and_mi13_staleness_respects_llamacpp_server_clamp_and_batched_queue(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MI-06/MI-13/MI-04: Clamped server_n_ctx row is not stale; batched re-enrich advances."""
    models_fixture = json.loads(
        await asyncio.to_thread(
            (FIXTURES_DIR / "llamacpp_models.json").read_text,
            encoding="utf-8",
        )
    )
    props_8k = {"default_generation_settings": {"n_ctx": 8192}}

    def _llama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/props":
            return httpx.Response(200, json=props_8k)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json=models_fixture)
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="llamacpp",
        LLM_BASE_URL="http://127.0.0.1:8081",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_llama_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        feed_id = uuid.uuid4()
        fresh_item_id = uuid.uuid4()
        async with session_factory() as s:
            # Stored llm_num_ctx = 32768, but llama-server restarted with -c 8192!
            app_row = await s.get(AppSettings, 1)
            assert app_row is not None
            app_row.llm_chat_model = "qwen3.5:35b-a3b-q8_0"
            app_row.llm_num_ctx = 32768

            s.add(
                Feed(
                    id=feed_id,
                    title="Llama Feed",
                    feed_url="https://ex.test/mi06.xml",
                    status="active",
                )
            )
            now_mi06 = datetime.now(UTC)
            s.add(
                Item(
                    id=fresh_item_id,
                    feed_id=feed_id,
                    guid="mi06-fresh",
                    title="Clamped Item",
                    raw_url="https://ex.test/mi06-fresh",
                    canonical_url="https://ex.test/mi06-fresh",
                    fetched_at=now_mi06,
                    read_state_updated_at=now_mi06,
                    starred_updated_at=now_mi06,
                    state="unread",
                )
            )
            s.add(
                ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=fresh_item_id,
                    is_current=True,
                    status="completed",
                    model_name="qwen3.5:35b-a3b-q8_0",
                    num_ctx=8192,
                )
            )
            await sync_log.record(
                s,
                [
                    SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert"),
                    SyncEvent("feed", feed_id, "upsert"),
                    SyncEvent("item", fresh_item_id, "upsert"),
                ],
            )
            await s.commit()

        # MI-06: Effective num_ctx is clamped to server_n_ctx=8192, so 8192 row is NOT stale!
        r_est = await client.get("/api/v1/llm/re-enrich-estimate")
        assert r_est.status_code == 200
        assert r_est.json()["effective_num_ctx"] == 8192
        assert r_est.json()["eligible_count"] == 0

        # MI-04 + MI-13: Add 5 stale unread items and prove repeated limit=2 clicks advance
        # cleanly through the backlog until eligible_count reaches 0!
        async with session_factory() as s:
            for idx in range(5):
                iid = uuid.uuid4()
                now_s = datetime.now(UTC)
                s.add(
                    Item(
                        id=iid,
                        feed_id=feed_id,
                        guid=f"mi06-stale-{idx}",
                        title=f"Stale {idx}",
                        raw_url=f"https://ex.test/mi06-stale-{idx}",
                        canonical_url=f"https://ex.test/mi06-stale-{idx}",
                        fetched_at=now_s,
                        read_state_updated_at=now_s,
                        starred_updated_at=now_s,
                        state="unread",
                    )
                )
                s.add(
                    ItemEnrichment(
                        id=uuid.uuid4(),
                        item_id=iid,
                        is_current=True,
                        status="completed",
                        model_name="mistral-small:24b",
                        num_ctx=8192,
                    )
                )
                await sync_log.record(s, [SyncEvent("item", iid, "upsert")])
            await s.commit()

        est0 = (await client.get("/api/v1/llm/re-enrich-estimate?limit=2")).json()
        assert est0["eligible_count"] == 5
        assert est0["capped_count"] == 2

        b1 = (await client.post("/api/v1/llm/re-enrich-unread", json={"limit": 2})).json()
        assert b1["enqueued_count"] == 2
        assert b1["already_active_count"] == 0
        assert (await client.get("/api/v1/llm/re-enrich-estimate?limit=2")).json()[
            "eligible_count"
        ] == 3

        b2 = (await client.post("/api/v1/llm/re-enrich-unread", json={"limit": 2})).json()
        assert b2["enqueued_count"] == 2
        assert b2["already_active_count"] == 2
        assert (await client.get("/api/v1/llm/re-enrich-estimate?limit=2")).json()[
            "eligible_count"
        ] == 1

        b3 = (await client.post("/api/v1/llm/re-enrich-unread", json={"limit": 2})).json()
        assert b3["enqueued_count"] == 1
        assert b3["already_active_count"] == 4
        assert (await client.get("/api/v1/llm/re-enrich-estimate?limit=2")).json()[
            "eligible_count"
        ] == 0
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-07: Active fit parity across /system/health, /llm/config, /llm/models & CLI
# ---------------------------------------------------------------------------


async def test_mi07_active_fit_parity_across_health_config_models_and_cli(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MI-07: Unvetted active Ollama model reports identical fit across all 4 surfaces."""
    show_fixture = json.loads(
        await asyncio.to_thread(
            (FIXTURES_DIR / "ollama_show_unvetted.json").read_text,
            encoding="utf-8",
        )
    )

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "custom-unvetted:8b",
                            "size": 5 * 2**30,
                            "digest": "sha256:mi07unvetted",
                            "details": {"family": "llama", "parameter_size": "8B"},
                        },
                        {
                            "name": "nomic-embed-text:latest",
                            "size": 274 * 2**20,
                            "details": {"family": "nomic-bert"},
                        },
                    ]
                },
            )
        if req.url.path == "/api/show":
            return httpx.Response(200, json=show_fixture)
        return httpx.Response(404)

    async with session_factory() as s:
        row = await s.get(AppSettings, 1)
        assert row is not None
        row.llm_chat_model = "custom-unvetted:8b"
        row.llm_num_ctx = 8192
        await sync_log.record(s, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")])
        await s.commit()

    cfg = Settings(
        DATABASE_URL=str(db_engine.url.render_as_string(hide_password=False)),
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_GPU_BUDGET_GIB=32.0,
        LLM_MAX_NUM_CTX=65536,
        LLM_NUM_CTX=8192,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        r_models = await client.get("/api/v1/llm/models?include_catalog=false")
        assert r_models.status_code == 200
        active_rows = [m for m in r_models.json()["models"] if m["is_active"]]
        assert len(active_rows) == 1
        models_fit = active_rows[0]["fit"]
        assert models_fit["fit_status"] == "fits"

        r_cfg = await client.get("/api/v1/llm/config")
        assert r_cfg.status_code == 200
        cfg_fit = r_cfg.json()["fit"]

        r_health = await client.get("/api/v1/system/health")
        assert r_health.status_code == 200
        health_llm = r_health.json()["llm"]

        assert cfg_fit["fit_status"] == models_fit["fit_status"] == "fits"
        assert cfg_fit["estimated_memory_gib"] == models_fit["estimated_memory_gib"]
        assert health_llm["fit_status"] == models_fit["fit_status"] == "fits"
        assert health_llm["estimated_memory_gib"] == models_fit["estimated_memory_gib"]

        # CLI `smartrss llm health --json` parity
        cli_runner = CliRunner()
        with (
            patch("smartrss.cli.get_settings", return_value=cfg),
            patch(
                "smartrss.cli.LLMAdapter",
                side_effect=lambda s, **_kw: LLMAdapter(s, transport=httpx.MockTransport(_handler)),
            ),
        ):
            cli_res = await asyncio.to_thread(
                cli_runner.invoke, cli_app, ["llm", "health", "--json"]
            )
        assert cli_res.exit_code == 0, cli_res.output
        cli_health = json.loads(cli_res.output)
        assert cli_health["fit_status"] == models_fit["fit_status"] == "fits"
        assert cli_health["estimated_memory_gib"] == models_fit["estimated_memory_gib"]
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-09: Barrier-forced concurrency test for revert_llm_config_change fencing
# ---------------------------------------------------------------------------


async def test_mi09_revert_concurrent_with_set_fencing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MI-09: Overlapping revert & set -> exactly one succeeds and the other raises 409."""

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(_default_test_tags()))
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="mistral-small:24b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))
    try:
        # Establish initial set audit row so revert has a valid target
        async with session_factory() as s0:
            r0 = await apply_llm_config_change(
                s0,
                adapter,
                cfg,
                chat_model="gemma4:26b",
                set_chat_model=True,
                num_ctx=16384,
                set_num_ctx=True,
            )
            assert r0.changed is True

        # Drive concurrent set + revert pausing both right before Phase 2;
        # force set to enter Phase 2 first so revert MUST hit its fence (409 config_changed)!
        both_validated = asyncio.Event()
        set_done = asyncio.Event()
        validated_count = 0

        async def _hook_set() -> None:
            nonlocal validated_count
            validated_count += 1
            if validated_count == 2:
                both_validated.set()
            await both_validated.wait()

        async def _hook_revert() -> None:
            nonlocal validated_count
            validated_count += 1
            if validated_count == 2:
                both_validated.set()
            await both_validated.wait()
            await set_done.wait()

        async def _run_set() -> str:
            async with session_factory() as s1:
                try:
                    await apply_llm_config_change(
                        s1,
                        adapter,
                        cfg,
                        num_ctx=32768,
                        set_num_ctx=True,
                        before_phase2_hook=_hook_set,
                    )
                    return "ok"
                except LLMConfigConcurrentChangeError:
                    return "conflict"
                finally:
                    set_done.set()

        async def _run_revert() -> str:
            async with session_factory() as s2:
                try:
                    await revert_llm_config_change(
                        s2,
                        adapter,
                        cfg,
                        before_phase2_hook=_hook_revert,
                    )
                    return "ok"
                except LLMConfigConcurrentChangeError:
                    return "conflict"

        res_set, res_revert = await asyncio.gather(_run_set(), _run_revert())
        assert res_set == "ok"
        assert res_revert == "conflict"

        # Verify stored row & audit log reflect only the winning set (32768), not the fenced revert
        async with session_factory() as sv:
            app_row = await sv.get(AppSettings, 1)
            assert app_row is not None
            assert (app_row.llm_chat_model, app_row.llm_num_ctx) == ("gemma4:26b", 32768)
            latest_audit = (
                await sv.execute(
                    sa.select(LlmConfigAudit)
                    .order_by(LlmConfigAudit.created_at.desc(), LlmConfigAudit.id.desc())
                    .limit(1)
                )
            ).scalar_one()
            assert latest_audit.action == "set"
            assert latest_audit.new_num_ctx == 32768
    finally:
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-10: No-op PATCH on tight/unknown config does not require confirm_fit
# ---------------------------------------------------------------------------


async def test_mi10_noop_patch_on_tight_or_unknown_does_not_require_confirm(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MI-10: No-op PATCH on an unconfigured (unknown) or tight config returns 200 changed=False."""

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(_default_test_tags()))
        return httpx.Response(404)

    empty_sysfs = tmp_path / "empty_sysfs"
    empty_sysfs.mkdir()
    monkeypatch.setattr("smartrss.domain.llm_config.DEFAULT_SYSFS_DRM_ROOT", empty_sysfs)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="gemma4:26b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=None,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        # First set explicitly with confirm_fit=true (unknown budget)
        r_set = await client.patch(
            "/api/v1/llm/config",
            json={"chat_model": "gemma4:26b", "num_ctx": 8192, "confirm_fit": True},
        )
        assert r_set.status_code == 200
        assert r_set.json()["changed"] is True

        # Now send identical no-op PATCH WITHOUT confirm_fit -> 200 changed=False (NOT 409!)
        r_noop = await client.patch(
            "/api/v1/llm/config",
            json={"chat_model": "gemma4:26b", "num_ctx": 8192, "confirm_fit": False},
        )
        assert r_noop.status_code == 200, r_noop.text
        assert r_noop.json()["changed"] is False
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-03-F1: Cancellation or error during post-claim sync releases claimed job
# ---------------------------------------------------------------------------


async def test_mi03_f1_cancel_and_error_during_post_claim_sync_release_job(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MI-03-F1: Cancel or error in _sync_slot_llm_config_for_dispatch releases job to queued/0."""

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(_default_test_tags()))
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="mistral-small:24b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
        LLM_EMBED_MODEL="",
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))

    now = datetime.now(UTC)
    feed_id = uuid.uuid4()
    item_id = uuid.uuid4()
    async with session_factory() as s:
        s.add(Feed(id=feed_id, title="F1", feed_url="https://ex.test/mi03f1.xml", status="active"))
        s.add(
            Item(
                id=item_id,
                feed_id=feed_id,
                guid="mi03f1-1",
                title="Cancel Test",
                raw_url="https://ex.test/mi03f1-1",
                canonical_url="https://ex.test/mi03f1-1",
                fetched_at=now,
                read_state_updated_at=now,
                starred_updated_at=now,
                extraction_status="ok",
                extracted_text="Body text. " * 20,
            )
        )
        await sync_log.record(
            s, [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item_id, "upsert")]
        )
        job_id = await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item_id}",
            feed_id=feed_id,
            item_id=item_id,
            priority=10,
        )
        await s.commit()
    assert job_id is not None

    try:
        # 1. Daemon loop cancelled inside _sync_slot_llm_config_for_dispatch -> ('queued', 0)
        entered_daemon = asyncio.Event()

        async def _slow_sync_daemon(*_a: Any, **_kw: Any) -> Any:
            entered_daemon.set()
            await asyncio.sleep(30.0)

        monkeypatch.setattr(
            "smartrss.worker.llm_slot._sync_slot_llm_config_for_dispatch", _slow_sync_daemon
        )
        stop_d = asyncio.Event()
        d_task = asyncio.create_task(
            run_llm_daemon_loop(
                db_engine,
                session_factory,
                adapter,
                worker_id="mi03f1-daemon-cancel",
                stop=stop_d,
                settings=cfg,
                idle_poll_seconds=0.05,
            )
        )
        await asyncio.wait_for(entered_daemon.wait(), timeout=5.0)
        d_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await d_task
        async with session_factory() as s:
            j = await s.get(Job, job_id)
            assert j is not None and (j.status, j.attempts) == ("queued", 0)

        # 2. run_llm_once_slot cancelled inside _sync_slot_llm_config_for_dispatch -> ('queued', 0)
        entered_once = asyncio.Event()

        async def _slow_sync_once(*_a: Any, **_kw: Any) -> Any:
            entered_once.set()
            await asyncio.sleep(30.0)

        monkeypatch.setattr(
            "smartrss.worker.llm_slot._sync_slot_llm_config_for_dispatch", _slow_sync_once
        )
        io_done = asyncio.Event()
        io_done.set()
        work_changed = asyncio.Event()
        o_task = asyncio.create_task(
            run_llm_once_slot(
                db_engine,
                session_factory,
                adapter,
                worker_id="mi03f1-once-cancel",
                allowed_job_types=("enrich_item",),
                deadline=asyncio.get_running_loop().time() + 30.0,
                io_done=io_done,
                work_changed=work_changed,
                settings=cfg,
            )
        )
        await asyncio.wait_for(entered_once.wait(), timeout=5.0)
        o_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await o_task
        async with session_factory() as s:
            j = await s.get(Job, job_id)
            assert j is not None and (j.status, j.attempts) == ("queued", 0)

        # 3. Daemon loop raises RuntimeError in _sync_slot_llm_config_for_dispatch -> ('queued', 0)
        errored_daemon = asyncio.Event()

        async def _err_sync_daemon(*_a: Any, **_kw: Any) -> Any:
            errored_daemon.set()
            raise RuntimeError("transient post-claim db blip")

        monkeypatch.setattr(
            "smartrss.worker.llm_slot._sync_slot_llm_config_for_dispatch", _err_sync_daemon
        )
        stop_e = asyncio.Event()
        de_task = asyncio.create_task(
            run_llm_daemon_loop(
                db_engine,
                session_factory,
                adapter,
                worker_id="mi03f1-daemon-err",
                stop=stop_e,
                settings=cfg,
                idle_poll_seconds=0.5,
            )
        )
        await asyncio.wait_for(errored_daemon.wait(), timeout=5.0)
        await asyncio.sleep(0.05)
        stop_e.set()
        await asyncio.wait_for(de_task, timeout=5.0)
        async with session_factory() as s:
            j = await s.get(Job, job_id)
            assert j is not None and (j.status, j.attempts) == ("queued", 0)

        # 4. run_llm_once_slot raises RuntimeError in post-claim sync -> ('queued', 0)
        with pytest.raises(RuntimeError, match="transient post-claim db blip"):
            await run_llm_once_slot(
                db_engine,
                session_factory,
                adapter,
                worker_id="mi03f1-once-err",
                allowed_job_types=("enrich_item",),
                deadline=asyncio.get_running_loop().time() + 30.0,
                io_done=io_done,
                work_changed=work_changed,
                settings=cfg,
            )
        async with session_factory() as s:
            j = await s.get(Job, job_id)
            assert j is not None and (j.status, j.attempts) == ("queued", 0)
    finally:
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-03-F2: run_llm_once_slot unloads previous model on mid-claim config switch
# ---------------------------------------------------------------------------


async def test_mi03_f2_run_llm_once_slot_unloads_previous_model_on_mid_claim_config_change(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MI-03-F2: Cron run_llm_once_slot unloads prev model before chat when config changes."""
    events_log: list[tuple[str, str, int]] = []
    job_count = 0
    hook_calls = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal job_count
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(_default_test_tags()))
        if req.url.path == "/api/chat":
            body = json.loads(req.content.decode("utf-8"))
            if body.get("keep_alive") == 0 and body.get("messages") == []:
                events_log.append(("unload", body["model"], 0))
                return httpx.Response(200, json={"done": True})
            job_count += 1
            events_log.append(("chat", body["model"], body["options"]["num_ctx"]))
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "tldr": f"Once {job_count}",
                                "takeaways": ["A", "B"],
                                "depth_type": "news-brief",
                                "tags": ["tech"],
                                "relevance_tier": 3,
                                "relevance_rationale": "Ok",
                            }
                        ),
                    },
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 100,
                    "eval_count": 30,
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="mistral-small:24b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
        LLM_EMBED_MODEL="",
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))

    now = datetime.now(UTC)
    feed_id = uuid.uuid4()
    item1_id = uuid.uuid4()
    item2_id = uuid.uuid4()
    async with session_factory() as s:
        s.add(Feed(id=feed_id, title="F2", feed_url="https://ex.test/mi03f2.xml", status="active"))
        s.add_all(
            [
                Item(
                    id=item1_id,
                    feed_id=feed_id,
                    guid="mi03f2-1",
                    title="Once 1",
                    raw_url="https://ex.test/mi03f2-1",
                    canonical_url="https://ex.test/mi03f2-1",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                    extraction_status="ok",
                    extracted_text="Once body 1. " * 20,
                ),
                Item(
                    id=item2_id,
                    feed_id=feed_id,
                    guid="mi03f2-2",
                    title="Once 2",
                    raw_url="https://ex.test/mi03f2-2",
                    canonical_url="https://ex.test/mi03f2-2",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                    extraction_status="ok",
                    extracted_text="Once body 2. " * 20,
                ),
            ]
        )
        await sync_log.record(
            s,
            [
                SyncEvent("feed", feed_id, "upsert"),
                SyncEvent("item", item1_id, "upsert"),
                SyncEvent("item", item2_id, "upsert"),
            ],
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item1_id}",
            feed_id=feed_id,
            item_id=item1_id,
            priority=10,
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item2_id}",
            feed_id=feed_id,
            item_id=item2_id,
            priority=20,
        )
        await s.commit()

    async def _before_claim() -> None:
        nonlocal hook_calls
        hook_calls += 1
        if hook_calls == 2:
            async with session_factory() as ps:
                await apply_llm_config_change(
                    ps,
                    adapter,
                    cfg,
                    chat_model="gemma4:26b",
                    set_chat_model=True,
                    num_ctx=32768,
                    set_num_ctx=True,
                    actor_type="api",
                )

    io_done = asyncio.Event()
    io_done.set()
    work_changed = asyncio.Event()
    try:
        await run_llm_once_slot(
            db_engine,
            session_factory,
            adapter,
            worker_id="mi03f2-once",
            allowed_job_types=("enrich_item",),
            deadline=asyncio.get_running_loop().time() + 30.0,
            io_done=io_done,
            work_changed=work_changed,
            settings=cfg,
            before_claim_hook=_before_claim,
        )
        assert job_count == 2
        assert events_log == [
            ("chat", "mistral-small:24b", 8192),
            ("unload", "mistral-small:24b", 0),
            ("chat", "gemma4:26b", 32768),
        ]
    finally:
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-05-F1: Revert rejects a target num_ctx below the active prompt floor
# ---------------------------------------------------------------------------


async def test_mi05_f1_revert_rejects_target_below_active_prompt_floor(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MI-05-F1: Revert back to a num_ctx below the grown active prompt floor returns 422."""

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(_default_test_tags()))
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="gemma4:26b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        # 1. Set num_ctx=3072 while interest profile is empty -> 200
        assert (await client.patch("/api/v1/llm/config", json={"num_ctx": 3072})).status_code == 200

        # 2. Grow active InterestProfile so floor exceeds 3072
        async with session_factory() as s:
            existing = list(
                (
                    await s.execute(
                        sa.select(InterestProfile).where(InterestProfile.is_active.is_(True))
                    )
                )
                .scalars()
                .all()
            )
            for ep in existing:
                ep.is_active = False
            s.add(
                InterestProfile(
                    id=uuid.uuid4(),
                    version=101,
                    profile_markdown=("# Interests\n- " + ("distributed consensus " * 600)),
                    is_active=True,
                )
            )
            await sync_log.record(
                s, [SyncEvent("interest_profile", INTEREST_PROFILE_ENTITY_ID, "upsert")]
            )
            await s.commit()

        # 3. Raise num_ctx to 4096 -> 200 (latest audit now has prev_num_ctx=3072)
        assert (await client.patch("/api/v1/llm/config", json={"num_ctx": 4096})).status_code == 200

        # 4. Revert back to 3072 MUST fail with 422 naming minimum workable num_ctx!
        r_rev = await client.post("/api/v1/llm/config/revert", json={})
        assert r_rev.status_code == 422, r_rev.text
        assert "minimum workable num_ctx" in r_rev.json()["detail"]["message"]
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-04-F1: Completed row with NULL model_name is both counted AND enqueued
# ---------------------------------------------------------------------------


async def test_mi04_f1_completed_row_with_null_model_name_is_enqueued(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """MI-04-F1: NULL-safe SQL filter enqueues a completed row whose model_name is NULL."""

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(_default_test_tags()))
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="gemma4:26b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        now = datetime.now(UTC)
        feed_id = uuid.uuid4()
        fresh_id = uuid.uuid4()
        null_model_id = uuid.uuid4()
        async with session_factory() as s:
            s.add(
                Feed(id=feed_id, title="F4", feed_url="https://ex.test/mi04f1.xml", status="active")
            )
            s.add_all(
                [
                    Item(
                        id=fresh_id,
                        feed_id=feed_id,
                        guid="mi04f1-fresh",
                        title="Fresh",
                        raw_url="https://ex.test/mi04f1-fresh",
                        canonical_url="https://ex.test/mi04f1-fresh",
                        fetched_at=now,
                        read_state_updated_at=now,
                        starred_updated_at=now,
                        state="unread",
                    ),
                    Item(
                        id=null_model_id,
                        feed_id=feed_id,
                        guid="mi04f1-null",
                        title="Null Model",
                        raw_url="https://ex.test/mi04f1-null",
                        canonical_url="https://ex.test/mi04f1-null",
                        fetched_at=now,
                        read_state_updated_at=now,
                        starred_updated_at=now,
                        state="unread",
                    ),
                ]
            )
            s.add_all(
                [
                    # Fresh row ensures fresh_raw_models is non-empty (enters SQL exclusion path)
                    ItemEnrichment(
                        id=uuid.uuid4(),
                        item_id=fresh_id,
                        is_current=True,
                        status="completed",
                        model_name="gemma4:26b",
                        num_ctx=8192,
                    ),
                    # Legacy/hand-edited completed row with NULL model_name
                    ItemEnrichment(
                        id=uuid.uuid4(),
                        item_id=null_model_id,
                        is_current=True,
                        status="completed",
                        model_name=None,
                        num_ctx=8192,
                    ),
                ]
            )
            await sync_log.record(
                s,
                [
                    SyncEvent("feed", feed_id, "upsert"),
                    SyncEvent("item", fresh_id, "upsert"),
                    SyncEvent("item", null_model_id, "upsert"),
                ],
            )
            await s.commit()

        est_before = (await client.get("/api/v1/llm/re-enrich-estimate")).json()
        assert est_before["eligible_count"] == 1

        enq = (await client.post("/api/v1/llm/re-enrich-unread", json={"limit": 50})).json()
        assert enq["enqueued_count"] == 1

        est_after = (await client.get("/api/v1/llm/re-enrich-estimate")).json()
        assert est_after["eligible_count"] == 0
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# MI-03-F3: Errors escaping a stage executor count an attempt (no infinite spin)
# ---------------------------------------------------------------------------


async def test_mi03_f3_stage_executor_error_counts_attempt_and_does_not_spin(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MI-03-F3: Stage-executor errors must NOT release the job with attempts-1."""

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(_default_test_tags()))
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="gemma4:26b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
        LLM_EMBED_MODEL="",
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))

    now = datetime.now(UTC)
    feed_id = uuid.uuid4()
    item1_id = uuid.uuid4()
    item2_id = uuid.uuid4()
    async with session_factory() as s:
        s.add(Feed(id=feed_id, title="F3", feed_url="https://ex.test/mi03f3.xml", status="active"))
        s.add_all(
            [
                Item(
                    id=item1_id,
                    feed_id=feed_id,
                    guid="mi03f3-1",
                    title="Daemon Stage Error",
                    raw_url="https://ex.test/mi03f3-1",
                    canonical_url="https://ex.test/mi03f3-1",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                    extraction_status="ok",
                    extracted_text="Body 1. " * 20,
                ),
                Item(
                    id=item2_id,
                    feed_id=feed_id,
                    guid="mi03f3-2",
                    title="Once Stage Error",
                    raw_url="https://ex.test/mi03f3-2",
                    canonical_url="https://ex.test/mi03f3-2",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                    extraction_status="ok",
                    extracted_text="Body 2. " * 20,
                ),
            ]
        )
        await sync_log.record(
            s,
            [
                SyncEvent("feed", feed_id, "upsert"),
                SyncEvent("item", item1_id, "upsert"),
                SyncEvent("item", item2_id, "upsert"),
            ],
        )
        job1_id = await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item1_id}",
            feed_id=feed_id,
            item_id=item1_id,
            priority=10,
        )
        await s.commit()
    assert job1_id is not None

    daemon_calls = 0
    first_call = asyncio.Event()

    async def _always_raise(*_a: Any, **_kw: Any) -> Any:
        nonlocal daemon_calls
        daemon_calls += 1
        first_call.set()
        raise RuntimeError("unexpected stage executor crash")

    monkeypatch.setattr("smartrss.worker.llm_slot.execute_enrich_job_with_breaker", _always_raise)

    try:
        # 1. Daemon loop: stage error must count attempt (stay running, not spin at attempts=0)
        stop = asyncio.Event()
        d_task = asyncio.create_task(
            run_llm_daemon_loop(
                db_engine,
                session_factory,
                adapter,
                worker_id="mi03f3-daemon",
                stop=stop,
                settings=cfg,
                idle_poll_seconds=0.02,
            )
        )
        await asyncio.wait_for(first_call.wait(), timeout=5.0)
        # Allow multiple idle-poll intervals; a bug releasing with attempts=0 would spin here.
        await asyncio.sleep(0.25)
        stop.set()
        await asyncio.wait_for(d_task, timeout=5.0)

        assert daemon_calls == 1
        async with session_factory() as s:
            j1 = await s.get(Job, job1_id)
            assert j1 is not None and (j1.status, j1.attempts) == ("running", 1)

        # 2. run_llm_once_slot: stage error also counts attempt (not released to ('queued', 0))
        async with session_factory() as s:
            job2_id = await enqueue_job(
                s,
                job_type="enrich_item",
                dedupe_key=f"item:{item2_id}",
                feed_id=feed_id,
                item_id=item2_id,
                priority=10,
            )
            await s.commit()
        assert job2_id is not None

        io_done = asyncio.Event()
        io_done.set()
        work_changed = asyncio.Event()
        with pytest.raises(RuntimeError, match="unexpected stage executor crash"):
            await run_llm_once_slot(
                db_engine,
                session_factory,
                adapter,
                worker_id="mi03f3-once",
                allowed_job_types=("enrich_item",),
                deadline=asyncio.get_running_loop().time() + 30.0,
                io_done=io_done,
                work_changed=work_changed,
                settings=cfg,
            )
        assert daemon_calls == 2
        async with session_factory() as s:
            j2 = await s.get(Job, job2_id)
            assert j2 is not None and (j2.status, j2.attempts) == ("running", 1)
    finally:
        await adapter.aclose()
