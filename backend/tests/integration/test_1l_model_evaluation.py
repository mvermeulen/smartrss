"""Real-PostgreSQL 16 integration tests for Milestone 1l (1l-T05 through 1l-T13)."""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import make_alembic_config
from typer.testing import CliRunner

from smartrss.api.app import create_app
from smartrss.cli import app as cli_app
from smartrss.config import Settings
from smartrss.db.models import (
    Feed,
    FeedbackEvent,
    Item,
    ItemEnrichment,
    Job,
    ModelAbTrial,
    ModelComparisonVote,
    PromptConfig,
    ResearchSource,
    StageMetric,
    SyncChange,
)
from smartrss.db.sync_log import bypass_sync_guard
from smartrss.domain.bakeoff import (
    HHEM_MODEL_ID,
    HHEM_MODEL_REVISION,
    BakeoffReport,
)
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.jobs.metrics import query_metrics_summary
from smartrss.jobs.queue import claim_next_job, enqueue_job
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.bakeoff_runner import (
    BakeoffRunner,
    BakeoffValidationError,
    export_bakeoff_dataset,
    score_bakeoff_report_with_hhem,
)
from smartrss.llm.config_service import apply_llm_config_change, revert_llm_config_change
from smartrss.llm.hhem_client import HhemClient
from smartrss.llm.judge_runner import JudgePairInput, JudgeRunner, JudgeValidationError
from smartrss.security.auth import create_pairing_code, redeem_pairing_code
from smartrss.worker.llm_slot import LLMCircuitBreaker
from smartrss.worker.stages.shadow_enrich_item import (
    MAX_SHADOW_CONSECUTIVE_FAILURES,
    MAX_SHADOW_OUTAGE_RELEASES,
    SHADOW_ENRICH_JOB_TYPE,
    count_claimable_prod_llm_jobs,
    enqueue_shadow_enrich_batch,
    execute_shadow_enrich_job_with_breaker,
    is_shadow_claiming_allowed,
    run_shadow_enrich_item,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_ollama_tags_payload() -> dict[str, Any]:
    return {
        "models": [
            {
                "name": "qwen3.5:35b-a3b-q8_0",
                "size": int(35.21 * 2**30),
                "digest": "sha256:qwen35",
                "details": {"family": "qwen35moe", "context_length": 262144},
                "capabilities": ["completion", "thinking"],
            },
            {
                "name": "qwen3.5:35b-a3b-q8_0-ctx256k",
                "size": int(35.21 * 2**30),
                "digest": "sha256:qwen35ctx",
                "details": {
                    "parent_model": "qwen3.5:35b-a3b-q8_0",
                    "family": "qwen35moe",
                    "context_length": 262144,
                },
                "capabilities": ["completion", "thinking"],
            },
            {
                "name": "qwen4:35b-a3b",
                "size": int(21.5 * 2**30),
                "digest": "sha256:qwen4",
                "details": {"family": "qwen4", "context_length": 262144},
                "capabilities": ["completion", "thinking"],
            },
            {
                "name": "qwen3.5:122b",
                "size": int(70.1 * 2**30),
                "digest": "sha256:qwen122",
                "details": {"family": "qwen35moe", "context_length": 262144},
                "capabilities": ["completion", "thinking"],
            },
            {
                "name": "nomic-embed-text:latest",
                "size": int(0.26 * 2**30),
                "digest": "sha256:nomic",
                "details": {"family": "nomic-bert", "context_length": 2048},
                "capabilities": ["embedding"],
            },
        ]
    }


def _ollama_enrichment_json(tier: int = 4, tldr: str = "Article TL;DR.") -> str:
    return json.dumps(
        {
            "tldr": tldr,
            "takeaways": ["Key takeaway one.", "Key takeaway two."],
            "tags": ["systems", "linux"],
            "depth_type": "deep-dive",
            "relevance_tier": tier,
            "relevance_rationale": "Strong technical substance.",
        }
    )


async def _seed_article_item(
    session: AsyncSession,
    *,
    feed: Feed,
    idx: int,
    state: str = "unread",
    model_name: str = "qwen3.5:35b-a3b-q8_0",
    num_ctx: int | None = 8192,
    extracted_text: str | None = None,
    prompt_config_id: uuid.UUID | None = None,
    user_prompt_config_id: uuid.UUID | None = None,
    interest_profile_version: int | None = 1,
    feed_instructions_hash: str | None = None,
    depth_type: str = "deep-dive",
    tier: int = 4,
    with_research: bool = False,
) -> tuple[Item, ItemEnrichment]:
    now = datetime.now(UTC) - timedelta(hours=idx)
    item = Item(
        id=uuid.uuid4(),
        feed_id=feed.id,
        guid=f"guid-{feed.id}-{idx}-{uuid.uuid4()}",
        raw_url=f"https://example.org/posts/{idx}",
        canonical_url=f"https://example.org/posts/{idx}",
        title=f"Technical Article {idx}",
        fetched_at=now,
        published_at=now,
        extraction_status="ok",
        extracted_text=extracted_text
        or (f"Substantive technical article {idx} discussing Linux kernel I/O and memory. " * 15),
        raw_summary=f"Summary for article {idx}",
        state=state,
        read_state_updated_at=now,
        starred_updated_at=now,
    )
    session.add(item)
    await session.flush()

    if with_research:
        session.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=item.id,
                source_url=f"https://paper.example.org/p/{idx}.pdf",
                canonical_source_url=f"https://paper.example.org/p/{idx}.pdf",
                source_type="pdf",
                title="Primary Research Paper",
                trigger_reason="feed_policy",
                fetch_status="ok",
                extracted_excerpt="Primary source confirms 2x latency reduction.",
                created_at=now - timedelta(minutes=1),
            )
        )

    enr = ItemEnrichment(
        id=uuid.uuid4(),
        item_id=item.id,
        is_current=True,
        status="completed",
        prompt_config_id=prompt_config_id,
        user_prompt_config_id=user_prompt_config_id,
        interest_profile_version=interest_profile_version,
        model_name=model_name,
        num_ctx=num_ctx,
        tldr=f"Baseline TL;DR for item {idx}.",
        takeaways=[f"Baseline point A for {idx}.", f"Baseline point B for {idx}."],
        depth_type=depth_type,
        relevance_tier=tier,
        relevance_rationale="Baseline rationale.",
        research_context=(
            "Primary source confirms 2x latency reduction." if with_research else None
        ),
        feed_instructions_hash=feed_instructions_hash,
        parse_retries=0,
        created_at=now,
    )
    session.add(enr)
    await session.flush()
    return item, enr


# ---------------------------------------------------------------------------
# 1l-T05: Migration 0012 upgrade/downgrade/re-upgrade & DB constraints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1l_t05_migration_constraints_and_reversibility(
    test_db_url: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Downgrade to 0011 and re-upgrade to head cleanly
    cfg = make_alembic_config(test_db_url)
    alembic_command.downgrade(cfg, "0011_milestone_1k_model_settings")
    alembic_command.upgrade(cfg, "head")

    with bypass_sync_guard():
        async with session_factory() as session:
            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://t05.example/rss",
                title="T05 Feed",
                status="active",
            )
            session.add(feed)
            await session.flush()
            item, baseline = await _seed_article_item(session, feed=feed, idx=1)

            t1 = ModelAbTrial(
                id=uuid.uuid4(),
                name="Trial 1",
                status="active",
                baseline_model="qwen3.5:35b-a3b-q8_0",
                baseline_num_ctx=8192,
                candidate_model="qwen4:35b-a3b",
                candidate_num_ctx=8192,
                order_salt=secrets.token_hex(32),
            )
            session.add(t1)
            await session.commit()

        # Singleton active trial index blocks second active trial
        async with session_factory() as session:
            t2 = ModelAbTrial(
                id=uuid.uuid4(),
                name="Trial 2",
                status="active",
                baseline_model="qwen3.5:35b-a3b-q8_0",
                baseline_num_ctx=8192,
                candidate_model="gemma4:26b",
                candidate_num_ctx=8192,
                order_salt=secrets.token_hex(32),
            )
            session.add(t2)
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()

        # CHECK constraint rejects (trial_id NOT NULL, is_current=TRUE)
        async with session_factory() as session:
            bad_cur = ItemEnrichment(
                id=uuid.uuid4(),
                item_id=item.id,
                is_current=True,
                status="completed",
                model_name="qwen4:35b-a3b",
                trial_id=t1.id,
                baseline_enrichment_id=baseline.id,
            )
            session.add(bad_cur)
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()

        # CHECK constraint rejects (trial_id NOT NULL, baseline_enrichment_id IS NULL)
        async with session_factory() as session:
            bad_null_base = ItemEnrichment(
                id=uuid.uuid4(),
                item_id=item.id,
                is_current=False,
                status="completed",
                model_name="qwen4:35b-a3b",
                trial_id=t1.id,
                baseline_enrichment_id=None,
            )
            session.add(bad_null_base)
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()

        # Valid shadow succeeds, duplicate (trial_id, item_id) rejected, ON DELETE RESTRICT blocks
        async with session_factory() as session:
            shadow = ItemEnrichment(
                id=uuid.uuid4(),
                item_id=item.id,
                is_current=False,
                status="completed",
                model_name="qwen4:35b-a3b",
                trial_id=t1.id,
                baseline_enrichment_id=baseline.id,
            )
            session.add(shadow)
            await session.commit()

        async with session_factory() as session:
            dup_shadow = ItemEnrichment(
                id=uuid.uuid4(),
                item_id=item.id,
                is_current=False,
                status="completed",
                model_name="qwen4:35b-a3b",
                trial_id=t1.id,
                baseline_enrichment_id=baseline.id,
            )
            session.add(dup_shadow)
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()

        async with session_factory() as session:
            with pytest.raises(IntegrityError):
                await session.execute(sa.delete(ModelAbTrial).where(ModelAbTrial.id == t1.id))
                await session.commit()
            await session.rollback()


# ---------------------------------------------------------------------------
# 1l-T06: Bake-off export (stratified, frozen calibration/prompts, ME-08 cap, stage_metrics)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1l_t06_bakeoff_export_and_max_num_ctx_scaling(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    with bypass_sync_guard():
        async with session_factory() as session:
            art_feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://t06-art.example/rss",
                title="Long Articles",
                status="active",
                content_kind="article",
            )
            dig_feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://t06-dig.example/rss",
                title="Weekly Digest",
                status="active",
                content_kind="digest",
            )
            session.add_all([art_feed, dig_feed])
            await session.flush()

            # 50,000-char article for ME-08 cap test
            long_body = ("Kernel scheduler architecture writeup. " * 1400)[:50_000]
            long_item, _ = await _seed_article_item(
                session, feed=art_feed, idx=1, extracted_text=long_body, with_research=True
            )
            voted_item, _ = await _seed_article_item(session, feed=art_feed, idx=2)

            # Seed an organic thumbs_up feedback event so calibration freezes it
            session.add(
                FeedbackEvent(
                    id=uuid.uuid4(),
                    target_type="item",
                    target_id=voted_item.id,
                    feedback_type="thumbs_up",
                    reason_text="Great kernel analysis",
                    payload={"relevance_tier": 5},
                )
            )

            # Seed digest item
            now = datetime.now(UTC)
            dig_item = Item(
                id=uuid.uuid4(),
                feed_id=dig_feed.id,
                guid="dig-1",
                raw_url="https://t06-dig.example/issue-1",
                canonical_url="https://t06-dig.example/issue-1",
                title="Digest Issue 1",
                fetched_at=now,
                extraction_status="ok",
                extracted_text="Digest body text",
                state="unread",
                read_state_updated_at=now,
                starred_updated_at=now,
            )
            session.add(dig_item)
            await session.flush()
            session.add(
                ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=dig_item.id,
                    is_current=True,
                    status="completed",
                    model_name="qwen3.5:35b-a3b-q8_0",
                    num_ctx=8192,
                    digest_entries=[
                        {
                            "entry_id": "E1",
                            "headline": "Digest Story 1",
                            "source_excerpt": "Short excerpt.",
                            "relevance_tier": 4,
                            "links": [{"domain": "story.example"}],
                        }
                    ],
                )
            )

            # Seed stage_metrics: 14 ok enrich_item + 20 shadow_enrich_item (MUST be excluded!)
            for _ in range(14):
                session.add(
                    StageMetric(
                        job_type="enrich_item",
                        status="ok",
                        queue_wait_ms=10,
                        duration_ms=2000,
                    )
                )
            for _ in range(20):
                session.add(
                    StageMetric(
                        job_type="shadow_enrich_item",
                        status="ok",
                        queue_wait_ms=10,
                        duration_ms=2000,
                    )
                )
            session.add(
                StageMetric(
                    job_type="transcribe_audio",
                    status="ok",
                    queue_wait_ms=10,
                    duration_ms=840_000,  # 14 min over 14 days = 1.0 min/day
                )
            )
            await session.commit()

        async with session_factory() as session:
            ds_32k = await export_bakeoff_dataset(
                session,
                article_target=10,
                digest_target=5,
                max_num_ctx=32768,
                calibration_mode="production",
                volume_window_days=14,
            )
            assert ds_32k.supported_max_num_ctx == 32768
            assert ds_32k.max_extracted_chars >= 50_000
            long_case = next(c for c in ds_32k.cases if c.item_id == long_item.id)
            assert long_case.extracted_text is not None
            assert len(long_case.extracted_text) == 50_000
            assert len(long_case.calibration_examples) == 1
            assert ds_32k.prompts_snapshot.system_prompt_sha256
            assert ds_32k.measured_daily_volume.items_per_day == 1.0
            assert ds_32k.measured_daily_volume.transcriber_gpu_minutes_per_day == 1.0
            assert any(c.case_kind == "digest" for c in ds_32k.cases)

            # --calibration off freezes empty calibration_examples
            ds_off = await export_bakeoff_dataset(
                session, article_target=10, digest_target=5, calibration_mode="off"
            )
            assert all(c.calibration_examples == [] for c in ds_off.cases)


# ---------------------------------------------------------------------------
# 1l-T07: Bake-off runner (zero mutation, ME-01, ME-01-F1, --exclusive, HHEM)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1l_t07_bakeoff_runner_invariants_and_hhem(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    with bypass_sync_guard():
        async with session_factory() as session:
            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://t07.example/rss",
                title="T07 Feed",
                status="active",
            )
            session.add(feed)
            await session.flush()
            await _seed_article_item(session, feed=feed, idx=1)
            await _seed_article_item(session, feed=feed, idx=2)
            await session.commit()

        async with session_factory() as session:
            dataset = await export_bakeoff_dataset(session, max_num_ctx=16384)

    unloaded_models: list[str] = []
    chat_calls: list[str] = []
    loaded_in_ps: set[str] = {"qwen3.5:35b-a3b-q8_0"}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/ps":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": m, "size_vram": int(21.5 * 2**30)} for m in sorted(loaded_in_ps)
                    ]
                },
            )
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            if body.get("keep_alive") == 0:
                unloaded_models.append(body["model"])
                loaded_in_ps.discard(body["model"])
                return httpx.Response(200, json={"done": True})
            loaded_in_ps.add(body["model"])
            chat_calls.append(body["model"])
            tier = 5 if "qwen4" in body["model"] else 4
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "done": True,
                    "done_reason": "stop",
                    "load_duration": 500_000_000,
                    "prompt_eval_count": 300,
                    "eval_count": 80,
                    "prompt_eval_duration": 100_000_000,
                    "eval_duration": 400_000_000,
                    "message": {
                        "role": "assistant",
                        "content": _ollama_enrichment_json(tier=tier),
                    },
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://ollama:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0",
        LLM_NUM_CTX=8192,
        LLM_GPU_BUDGET_GIB=96.0,
    )

    async with LLMAdapter(cfg, transport=httpx.MockTransport(handler)) as adapter:
        runner = BakeoffRunner(
            adapter,
            settings=cfg,
            engine=db_engine,
            session_factory=session_factory,
            sysfs_root=tmp_path,
        )

        # ME-08: num_ctx > dataset.supported_max_num_ctx rejected
        with pytest.raises(BakeoffValidationError, match="supported_max_num_ctx"):
            await runner.run(dataset, models=["qwen3.5:35b-a3b-q8_0"], num_ctx=32768)

        # ME-01: cooperative mode rejected for non-active model
        with pytest.raises(BakeoffValidationError, match="--exclusive"):
            await runner.run(
                dataset,
                models=["qwen3.5:35b-a3b-q8_0", "qwen4:35b-a3b"],
                exclusive_lock=False,
            )

        # Exclusive mode: 2-pass noise floor on baseline + 1 pass on candidate + unload sequence
        async with session_factory() as s:
            before_enr_count = (
                await s.execute(sa.select(sa.func.count()).select_from(ItemEnrichment))
            ).scalar_one()
            before_sync_count = (
                await s.execute(sa.select(sa.func.count()).select_from(SyncChange))
            ).scalar_one()

        report = await runner.run(
            dataset,
            models=["qwen3.5:35b-a3b-q8_0", "qwen4:35b-a3b"],
            exclusive_lock=True,
            noise_floor=True,
        )
        assert report.completed is True
        assert "qwen3.5:35b-a3b-q8_0" in report.runs
        assert "qwen4:35b-a3b" in report.runs
        base_run = report.runs["qwen3.5:35b-a3b-q8_0"]
        assert base_run.noise_floor_pass2_summary is not None
        assert base_run.self_consistency is not None
        # Unloaded active before candidate AND unloaded candidate in finally (MC-05)
        assert "qwen3.5:35b-a3b-q8_0" in unloaded_models
        assert "qwen4:35b-a3b" in unloaded_models

        # Zero DB mutations!
        async with session_factory() as s:
            assert (
                await s.execute(sa.select(sa.func.count()).select_from(ItemEnrichment))
            ).scalar_one() == before_enr_count
            assert (
                await s.execute(sa.select(sa.func.count()).select_from(SyncChange))
            ).scalar_one() == before_sync_count

        # ME-01-F1: Cooperative mode on active model aborts if DB config changes mid-run
        seen_cases = 0

        def _mutate_config_after_first(_m: str, _p: int, _i: int, _t: int, _r: Any) -> None:
            nonlocal seen_cases
            seen_cases += 1

        # First case triggers config change in DB before second case acquires lock
        async def _cooperative_abort_test() -> BakeoffReport:
            orig_load = runner._load_active_prod_config
            call_n = 0

            async def _changing_load(*, catalog: Any, server_n_ctx: Any) -> tuple[str, int]:
                nonlocal call_n
                call_n += 1
                if call_n >= 3:
                    return ("qwen4:35b-a3b", 8192)
                return await orig_load(catalog=catalog, server_n_ctx=server_n_ctx)

            runner._load_active_prod_config = _changing_load  # type: ignore[method-assign]
            try:
                return await runner.run(
                    dataset,
                    models=["qwen3.5:35b-a3b-q8_0"],
                    exclusive_lock=False,
                    noise_floor=False,
                    on_case_complete=_mutate_config_after_first,
                )
            finally:
                runner._load_active_prod_config = orig_load  # type: ignore[method-assign]

        coop_rep = await _cooperative_abort_test()
        assert coop_rep.completed is False
        assert coop_rep.abort_reason == "active_config_changed"

    # Score BakeoffReport (including baseline pass 2) with mocked HhemClient
    def hhem_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "model_id": HHEM_MODEL_ID,
                    "model_revision": HHEM_MODEL_REVISION,
                    "foundation_id": "google/flan-t5-base",
                    "foundation_revision": "7bcac572ce56db69c1ea7c8af255c5d7c9672fc2",
                    "device": "cpu",
                },
            )
        body = json.loads(req.content)
        return httpx.Response(
            200,
            json={
                "scores": [0.85] * len(body["pairs"]),
                "model_id": HHEM_MODEL_ID,
                "model_revision": HHEM_MODEL_REVISION,
            },
        )

    async with HhemClient(
        "http://eval-hhem:8180", transport=httpx.MockTransport(hhem_handler)
    ) as hc:
        scored = await score_bakeoff_report_with_hhem(report, dataset, hc)
        b_run = scored.runs["qwen3.5:35b-a3b-q8_0"]
        assert b_run.summary.hhem is not None
        assert b_run.summary.hhem.model_revision == HHEM_MODEL_REVISION
        assert b_run.noise_floor_pass2_summary is not None
        assert b_run.noise_floor_pass2_summary.hhem is not None


# ---------------------------------------------------------------------------
# 1l-T08 (integration), 1l-T09: Shadow enrichment, non-starvation, ME-06-F1, auto-pause
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1l_t08_t09_shadow_enrichment_isolation_and_failure_handling(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    with bypass_sync_guard():
        async with session_factory() as session:
            sys_p = (
                await session.execute(
                    sa.select(PromptConfig).where(
                        PromptConfig.is_active.is_(True), PromptConfig.name == "enrichment_system"
                    )
                )
            ).scalar_one_or_none()
            usr_p = (
                await session.execute(
                    sa.select(PromptConfig).where(
                        PromptConfig.is_active.is_(True), PromptConfig.name == "enrichment_user"
                    )
                )
            ).scalar_one_or_none()

            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://t09.example/rss",
                title="T09 Feed",
                status="active",
                content_kind="article",
                curation_instructions="",  # feed_instructions_hash IS NULL (ME-02-F1!)
            )
            session.add(feed)
            await session.flush()

            item1, base1 = await _seed_article_item(
                session,
                feed=feed,
                idx=1,
                prompt_config_id=(sys_p.id if sys_p else None),
                user_prompt_config_id=(usr_p.id if usr_p else None),
                interest_profile_version=1,
                feed_instructions_hash=None,
                with_research=True,
            )
            item2, _base2 = await _seed_article_item(
                session,
                feed=feed,
                idx=2,
                prompt_config_id=(sys_p.id if sys_p else None),
                user_prompt_config_id=(usr_p.id if usr_p else None),
                interest_profile_version=1,
                feed_instructions_hash=None,
            )

            trial = ModelAbTrial(
                id=uuid.uuid4(),
                name="Shadow Trial",
                status="active",
                baseline_model="qwen3.5:35b-a3b-q8_0",
                baseline_num_ctx=8192,
                candidate_model="qwen4:35b-a3b",
                candidate_num_ctx=8192,
                daily_shadow_quota=10,
                queue_pause_threshold=20,
                order_salt=secrets.token_hex(32),
            )
            session.add(trial)

            # ME-05: 25 deferred refresh_digest_coverage + 25 poll_feed MUST NOT pause shadow!
            future_run_after = datetime.now(UTC) + timedelta(hours=12)
            for i in range(25):
                session.add(
                    Job(
                        job_type="refresh_digest_coverage",
                        dedupe_key=f"def-cov-{i}",
                        priority=80,
                        status="queued",
                        run_after=future_run_after,
                    )
                )
                session.add(
                    Job(
                        job_type="poll_feed",
                        dedupe_key=f"poll-{i}",
                        priority=50,
                        status="queued",
                    )
                )
            await session.commit()

        async with session_factory() as session:
            assert await count_claimable_prod_llm_jobs(session) == 0
            allowed, _ = await is_shadow_claiming_allowed(
                session, chat_breaker_open=False, chat_breaker_half_open=False
            )
            assert allowed is True
            # Open/half-open chat_breaker blocks shadow claiming (ME-06)
            assert (
                await is_shadow_claiming_allowed(
                    session, chat_breaker_open=True, chat_breaker_half_open=False
                )
            )[0] is False
            assert (
                await is_shadow_claiming_allowed(
                    session, chat_breaker_open=False, chat_breaker_half_open=True
                )
            )[0] is False

            # Enqueue shadow batch — NULL feed_instructions_hash IS eligible (ME-02-F1)
            enqueued = await enqueue_shadow_enrich_batch(session)
            assert enqueued == 2
            await session.commit()

            # 20 claimable enrich_item jobs DO pause shadow claiming (ME-05)
            for i in range(20):
                await enqueue_job(
                    session, job_type="enrich_item", dedupe_key=f"prod-enr-{i}", priority=50
                )
            await session.commit()
            assert await count_claimable_prod_llm_jobs(session) == 20
            assert (
                await is_shadow_claiming_allowed(
                    session, chat_breaker_open=False, chat_breaker_half_open=False
                )
            )[0] is False
            # Clean up prod jobs so we can execute shadow jobs
            await session.execute(sa.delete(Job).where(Job.job_type == "enrich_item"))
            await session.commit()

    # Execute first shadow job -> succeeds, writes non-current shadow row, ZERO sync_changes (D10)
    def ok_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        return httpx.Response(
            200,
            json={
                "model": "qwen4:35b-a3b",
                "done": True,
                "message": {
                    "role": "assistant",
                    "content": _ollama_enrichment_json(tier=5, tldr="Shadow candidate TL;DR."),
                },
            },
        )

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://ollama:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0",
        LLM_NUM_CTX=8192,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    async with session_factory() as s:
        sync_before = (
            await s.execute(sa.select(sa.func.count()).select_from(SyncChange))
        ).scalar_one()
        job1 = await claim_next_job(s, worker_id="w1", job_types=(SHADOW_ENRICH_JOB_TYPE,))
        await s.commit()
    assert job1 is not None

    async with LLMAdapter(cfg, transport=httpx.MockTransport(ok_handler)) as adapter:
        outcome = await run_shadow_enrich_item(
            session_factory,
            adapter,
            job=job1,
            worker_id="w1",
            claimed_attempt=job1.attempts,
            settings=cfg,
        )
        assert outcome == "completed"

    # D10 integration checks: zero sync_changes, shadow row excluded from jobs/metrics retry_sql!
    async with session_factory() as s:
        sync_after = (
            await s.execute(sa.select(sa.func.count()).select_from(SyncChange))
        ).scalar_one()
        assert sync_after == sync_before
        shadow_row = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.trial_id == trial.id, ItemEnrichment.item_id == job1.item_id
                )
            )
        ).scalar_one()
        assert shadow_row.is_current is False
        assert shadow_row.baseline_enrichment_id is not None
        # Add parse_retries=2 on shadow row & verify compute_system_metrics ignores it (ME-04)
        with bypass_sync_guard():
            shadow_row.parse_retries = 2
            await s.commit()
        metrics = await query_metrics_summary(s, window="24h")
        assert all(row["model_name"] != "qwen4:35b-a3b" for row in metrics["llm_breakdown"])

    # ME-06-F1: Runtime unreachable -> bounded MAX_SHADOW_OUTAGE_RELEASES = 3 (0 failures)
    def unreachable_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="runtime down")

    async with session_factory() as s:
        job2 = await claim_next_job(s, worker_id="w1", job_types=(SHADOW_ENRICH_JOB_TYPE,))
        await s.commit()
    assert job2 is not None

    async with LLMAdapter(cfg, transport=httpx.MockTransport(unreachable_handler)) as adapter:
        for expected_rel in range(1, MAX_SHADOW_OUTAGE_RELEASES + 1):
            res = await execute_shadow_enrich_job_with_breaker(
                session_factory, adapter, job=job2, worker_id="w1", settings=cfg
            )
            assert res == "outage_released"
            async with session_factory() as s:
                tr = await s.get(ModelAbTrial, trial.id)
                assert tr is not None and tr.consecutive_failures == 0 and tr.status == "active"
                await s.execute(
                    sa.update(Job).where(Job.id == job2.id).values(run_after=sa.func.now())
                )
                await s.commit()
                job2 = await claim_next_job(s, worker_id="w1", job_types=(SHADOW_ENRICH_JOB_TYPE,))
                await s.commit()
            assert job2 is not None
            assert (job2.payload or {}).get("outage_releases") == expected_rel

        # 4th outage exceeds cap -> fails cleanly (bounded termination)
        res_cap = await execute_shadow_enrich_job_with_breaker(
            session_factory, adapter, job=job2, worker_id="w1", settings=cfg
        )
        assert res_cap == "outage_failed"

    # ME-06-F1: Candidate hangs while runtime probe is OK -> counts toward 5-failure auto-pause
    def candidate_timeout_healthy_runtime(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        return httpx.Response(504, text="candidate timed out")

    prod_breaker = LLMCircuitBreaker()
    async with LLMAdapter(
        cfg, transport=httpx.MockTransport(candidate_timeout_healthy_runtime)
    ) as adapter:
        for attempt_i in range(MAX_SHADOW_CONSECUTIVE_FAILURES):
            async with session_factory() as s:
                jid = await enqueue_job(
                    s,
                    job_type=SHADOW_ENRICH_JOB_TYPE,
                    dedupe_key=f"shadow-fail-{attempt_i}",
                    feed_id=feed.id,
                    item_id=item2.id,
                    priority=120,
                    max_attempts=1,
                    payload={"trial_id": str(trial.id)},
                )
                await s.commit()
                assert jid is not None
                j = await claim_next_job(s, worker_id="w1", job_types=(SHADOW_ENRICH_JOB_TYPE,))
                await s.commit()
            assert j is not None
            out = await execute_shadow_enrich_job_with_breaker(
                session_factory, adapter, job=j, worker_id="w1", settings=cfg
            )
            if attempt_i < MAX_SHADOW_CONSECUTIVE_FAILURES - 1:
                assert out == "candidate_failed"
            else:
                assert out == "candidate_auto_paused"

    assert prod_breaker.is_open is False
    async with session_factory() as s:
        tr = await s.get(ModelAbTrial, trial.id)
        assert tr is not None
        assert tr.status == "paused"
        assert tr.consecutive_failures == MAX_SHADOW_CONSECUTIVE_FAILURES
        assert tr.pause_reason and "auto_paused_candidate_failures" in tr.pause_reason

        # Re-activate trial and verify Level-2 config change + revert auto-pause in tx (ME-02)
        tr.status = "active"
        tr.consecutive_failures = 0
        tr.pause_reason = None
        await s.commit()

    async with LLMAdapter(cfg, transport=httpx.MockTransport(ok_handler)) as adapter:
        async with session_factory() as s:
            await apply_llm_config_change(
                s,
                adapter,
                cfg,
                chat_model="qwen4:35b-a3b",
                set_chat_model=True,
                actor_type="api",
            )
        async with session_factory() as s:
            tr = await s.get(ModelAbTrial, trial.id)
            assert tr is not None
            assert tr.status == "paused"
            assert tr.pause_reason and "auto_paused_config_change" in tr.pause_reason

        # Revert back to baseline -> succeeds
        async with session_factory() as s:
            await revert_llm_config_change(s, adapter, cfg, actor_type="api")


# ---------------------------------------------------------------------------
# 1l-T10: Blind A/B REST API (auth, unread-first, pair_token, ME-02-F2, ME-03, ME-16)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1l_t10_blind_ab_rest_api_end_to_end(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    def ollama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/show":
            return httpx.Response(200, json={"model_info": {}})
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://ollama:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        LLM_NUM_CTX=8192,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(ollama_handler))
    app = create_app(
        settings=cfg,
        engine=db_engine,
        session_factory=session_factory,
        llm_adapter=adapter,
    )

    async with session_factory() as session:
        created_pair = await create_pairing_code(session, device_name="T10 Laptop")
        await session.commit()
    async with session_factory() as session:
        paired = await redeem_pairing_code(
            session, raw_code=created_pair.code, device_name="T10 Laptop", platform="ubuntu"
        )
        await session.commit()
    bearer = paired.bearer_token

    headers = {"Authorization": f"Bearer {bearer}", "Host": "localhost:8080"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8080"
    ) as client:
        # Unauthenticated rejected with 401
        r_unauth = await client.get("/api/v1/eval/trials", headers={"Host": "localhost:8080"})
        assert r_unauth.status_code == 401

        # ME-15: Canonical same model + ctx rejected with 422
        r_same = await client.post(
            "/api/v1/eval/trials",
            headers=headers,
            json={"candidate_model": "qwen3.5:35b-a3b-q8_0"},
        )
        assert r_same.status_code == 422

        # Create real trial (qwen3.5:35b-a3b-q8_0 vs qwen4:35b-a3b)
        r_create = await client.post(
            "/api/v1/eval/trials",
            headers=headers,
            json={"candidate_model": "qwen4:35b-a3b", "name": "API Trial"},
        )
        assert r_create.status_code == 201, r_create.text
        trial_data = r_create.json()
        trial_id = trial_data["id"]
        assert trial_data["baseline_model"] == "qwen3.5:35b-a3b-q8_0"
        assert trial_data["candidate_model"] == "qwen4:35b-a3b"

        # Seed 1 read item & 1 unread item with shadow rows (NULL feed_instructions_hash, ME-02-F1)
        with bypass_sync_guard():
            async with session_factory() as session:
                feed = Feed(
                    id=uuid.uuid4(),
                    feed_url="https://t10.example/rss",
                    title="T10 Feed",
                    status="active",
                )
                session.add(feed)
                await session.flush()
                read_item, read_base = await _seed_article_item(
                    session, feed=feed, idx=1, state="read"
                )
                unread_item, unread_base = await _seed_article_item(
                    session, feed=feed, idx=2, state="unread"
                )
                # Pre-existing thumbs_down on read_item to test ME-03 preservation!
                session.add(
                    FeedbackEvent(
                        id=uuid.uuid4(),
                        target_type="item",
                        target_id=read_item.id,
                        feedback_type="thumbs_down",
                        reason_text="prior_vote",
                        payload={"relevance_tier": 2},
                    )
                )
                for it, b in ((read_item, read_base), (unread_item, unread_base)):
                    session.add(
                        ItemEnrichment(
                            id=uuid.uuid4(),
                            item_id=it.id,
                            is_current=False,
                            status="completed",
                            prompt_config_id=b.prompt_config_id,
                            user_prompt_config_id=b.user_prompt_config_id,
                            interest_profile_version=b.interest_profile_version,
                            model_name="qwen4:35b-a3b",
                            num_ctx=8192,
                            tldr="Candidate blind summary",
                            takeaways=["Point 1", "Point 2"],
                            depth_type="deep-dive",
                            relevance_tier=5,
                            relevance_rationale="Candidate rationale",
                            feed_instructions_hash=None,
                            trial_id=uuid.UUID(trial_id),
                            baseline_enrichment_id=b.id,
                        )
                    )
                await session.commit()

        # GET /next serves UNREAD item first (ME-11) and strips all model/enrichment/timing keys!
        r_next = await client.get(f"/api/v1/eval/trials/{trial_id}/next", headers=headers)
        assert r_next.status_code == 200
        next_body = r_next.json()
        pair = next_body["pair"]
        assert pair is not None
        assert pair["item_id"] == str(unread_item.id)
        assert pair["item_state"] == "unread"
        for panel_key in ("panel_a", "panel_b"):
            assert "model_name" not in pair[panel_key]
            assert "num_ctx" not in pair[panel_key]
            assert "id" not in pair[panel_key]
            assert "latency_ms" not in pair[panel_key]

        # Wrong pair_token -> 409 pair_changed
        r_bad_tok = await client.post(
            f"/api/v1/eval/trials/{trial_id}/votes",
            headers=headers,
            json={
                "item_id": pair["item_id"],
                "pair_token": "0" * 64,
                "choice": "a",
            },
        )
        assert r_bad_tok.status_code == 409
        assert r_bad_tok.json()["detail"]["code"] == "pair_changed"

        # Valid vote with chosen_tier=5 records thumbs_up feedback with ab_compare reason (ME-03)
        r_vote = await client.post(
            f"/api/v1/eval/trials/{trial_id}/votes",
            headers=headers,
            json={
                "item_id": pair["item_id"],
                "pair_token": pair["pair_token"],
                "choice": "b",
                "chosen_tier": 5,
            },
        )
        assert r_vote.status_code == 200
        vb = r_vote.json()
        assert vb["recorded_feedback_type"] == "thumbs_up"
        assert vb["feedback_skip_reason"] is None

        # Pause trial -> voting on PAUSED trial allowed (ME-16), existing vote preserved (ME-03)
        r_pause = await client.patch(
            f"/api/v1/eval/trials/{trial_id}", headers=headers, json={"status": "paused"}
        )
        assert r_pause.status_code == 200
        r_next2 = await client.get(f"/api/v1/eval/trials/{trial_id}/next", headers=headers)
        pair2 = r_next2.json()["pair"]
        assert pair2["item_id"] == str(read_item.id)

        r_vote2 = await client.post(
            f"/api/v1/eval/trials/{trial_id}/votes",
            headers=headers,
            json={
                "item_id": pair2["item_id"],
                "pair_token": pair2["pair_token"],
                "choice": "a",
                "chosen_tier": 4,
            },
        )
        assert r_vote2.status_code == 200
        vb2 = r_vote2.json()
        assert vb2["recorded_feedback_type"] is None
        assert vb2["feedback_skip_reason"] == "existing_item_vote_preserved"

        # ME-02-F2: Re-enriching an item between GET and POST returns 409 pair_changed
        with bypass_sync_guard():
            async with session_factory() as session:
                item3, base3 = await _seed_article_item(session, feed=feed, idx=3, state="unread")
                shadow3 = ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=item3.id,
                    is_current=False,
                    status="completed",
                    prompt_config_id=base3.prompt_config_id,
                    user_prompt_config_id=base3.user_prompt_config_id,
                    interest_profile_version=base3.interest_profile_version,
                    model_name="qwen4:35b-a3b",
                    num_ctx=8192,
                    tldr="Shadow 3",
                    takeaways=["A", "B"],
                    depth_type="deep-dive",
                    relevance_tier=4,
                    feed_instructions_hash=base3.feed_instructions_hash,
                    trial_id=uuid.UUID(trial_id),
                    baseline_enrichment_id=base3.id,
                )
                session.add(shadow3)
                await session.commit()
        r_next3 = await client.get(f"/api/v1/eval/trials/{trial_id}/next", headers=headers)
        pair3 = r_next3.json()["pair"]
        assert pair3 is not None
        with bypass_sync_guard():
            async with session_factory() as session:
                b3 = await session.get(ItemEnrichment, base3.id)
                assert b3 is not None
                b3.is_current = False
                await session.commit()
        r_stale_vote = await client.post(
            f"/api/v1/eval/trials/{trial_id}/votes",
            headers=headers,
            json={
                "item_id": pair3["item_id"],
                "pair_token": pair3["pair_token"],
                "choice": "a",
            },
        )
        assert r_stale_vote.status_code == 409
        assert r_stale_vote.json()["detail"]["code"] == "pair_changed"

        # Complete trial -> further votes rejected with 409 trial_closed (ME-16)
        r_comp = await client.patch(
            f"/api/v1/eval/trials/{trial_id}", headers=headers, json={"status": "completed"}
        )
        assert r_comp.status_code == 200
        r_closed = await client.post(
            f"/api/v1/eval/trials/{trial_id}/votes",
            headers=headers,
            json={
                "item_id": pair3["item_id"],
                "pair_token": pair3["pair_token"],
                "choice": "a",
            },
        )
        assert r_closed.status_code == 409
        assert r_closed.json()["detail"]["code"] == "trial_closed"

        # Report includes summary (2 votes), unread_only_summary (1 vote), stale_pairs_count (1)
        r_rep = await client.get(f"/api/v1/eval/trials/{trial_id}/report", headers=headers)
        assert r_rep.status_code == 200
        rep_json = r_rep.json()
        assert rep_json["summary"]["total_votes"] == 2
        assert rep_json["unread_only_summary"]["total_votes"] == 1
        assert rep_json["stale_pairs_count"] == 1

    await adapter.aclose()


# ---------------------------------------------------------------------------
# 1l-T11: JudgeRunner integration (96 GiB gate, exclusive lock, dual-order, unload)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1l_t11_judge_runner_gates_dual_order_and_unload(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    with bypass_sync_guard():
        async with session_factory() as session:
            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://t11.example/rss",
                title="T11 Feed",
                status="active",
            )
            session.add(feed)
            await session.flush()
            await _seed_article_item(session, feed=feed, idx=1)
            await session.commit()
        async with session_factory() as session:
            ds = await export_bakeoff_dataset(session, max_num_ctx=16384)

    unloaded: list[str] = []
    judge_turn = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal judge_turn
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            if body.get("keep_alive") == 0:
                unloaded.append(body["model"])
                return httpx.Response(200, json={"done": True})
            if body["model"] == "qwen3.5:122b":
                judge_turn += 1
                # Forward: B wins; Reverse: A wins -> consistent candidate win
                winner = "B" if judge_turn % 2 == 1 else "A"
                return httpx.Response(
                    200,
                    json={
                        "model": "qwen3.5:122b",
                        "done": True,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "faithfulness_winner": winner,
                                    "usefulness_winner": winner,
                                    "overall_winner": winner,
                                    "rationale": "Candidate summary is more accurate.",
                                }
                            ),
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "done": True,
                    "message": {"role": "assistant", "content": _ollama_enrichment_json()},
                },
            )
        return httpx.Response(404)

    # First run bakeoff to get BakeoffReport
    cfg_96 = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://ollama:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0",
        LLM_NUM_CTX=8192,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    async with LLMAdapter(cfg_96, transport=httpx.MockTransport(handler)) as adapter:
        bo_rep = await BakeoffRunner(
            adapter,
            settings=cfg_96,
            engine=db_engine,
            session_factory=session_factory,
            sysfs_root=tmp_path,
        ).run(ds, models=["qwen3.5:35b-a3b-q8_0", "qwen4:35b-a3b"], exclusive_lock=True)

        # < 90 GiB tier gate refused
        cfg_32 = Settings(
            LLM_RUNTIME="ollama",
            LLM_BASE_URL="http://ollama:11434",
            LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0",
            LLM_GPU_BUDGET_GIB=32.0,
        )
        with pytest.raises(JudgeValidationError, match="96\\+ GiB"):
            await JudgeRunner(adapter, settings=cfg_32, engine=db_engine).run(
                bakeoff_report=bo_rep,
                dataset=ds,
                baseline_model="qwen3.5:35b-a3b-q8_0",
                candidate_model="qwen4:35b-a3b",
            )

        # 96 GiB judge succeeds in dual-order and unloads judge model in finally
        unloaded.clear()
        extra = JudgePairInput(
            item_id=uuid.uuid4(),
            source_set="ab_only",
            title="Extra AB Item",
            source_text="Source text.",
            baseline_summary="Base summary.",
            candidate_summary="Cand summary.",
        )
        j_rep = await JudgeRunner(
            adapter, settings=cfg_96, engine=db_engine, session_factory=session_factory
        ).run(
            bakeoff_report=bo_rep,
            dataset=ds,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            judge_model="qwen3.5:122b",
            ab_extra_pairs=[extra],
        )
        assert j_rep.completed is True
        assert j_rep.bakeoff_set_summary.candidate_wins == 1
        assert j_rep.ab_calibration_set_summary is not None
        assert j_rep.agreement_gate.agreement_gate_passed is False
        assert "qwen3.5:122b" in unloaded


# ---------------------------------------------------------------------------
# 1l-T12 & 1l-T13: `smartrss eval decide` CLI + catalog update + restore-drill DRILL_TABLES
# ---------------------------------------------------------------------------


def test_1l_t12_eval_decide_cli_and_catalog_guard(tmp_path: Path) -> None:
    from tests.unit.test_1l_bakeoff_domain import _make_bakeoff_report_for_decision

    runner = CliRunner()
    bo_path = tmp_path / "bakeoff.json"
    bo_rep = _make_bakeoff_report_for_decision()
    bo_path.write_text(bo_rep.model_dump_json(indent=2), encoding="utf-8")

    # Fake mini git checkout with docs/ and copied catalog.yaml
    fake_repo = tmp_path / "repo"
    (fake_repo / "docs" / "evaluations").mkdir(parents=True)
    cat_copy = fake_repo / "backend" / "src" / "smartrss" / "llm" / "catalog.yaml"
    cat_copy.parent.mkdir(parents=True)
    shutil.copy2(
        REPO_ROOT / "backend" / "src" / "smartrss" / "llm" / "catalog.yaml",
        cat_copy,
    )

    # 1. --apply-catalog rejects --out-record outside repo root (exit 2, ME-12)
    outside_record = tmp_path / "outside.md"
    res_out = runner.invoke(
        cli_app,
        [
            "eval",
            "decide",
            "--tier",
            "96",
            "--baseline",
            "qwen3.5:35b-a3b-q8_0",
            "--candidate",
            "qwen4:35b-a3b",
            "--bakeoff",
            str(bo_path),
            "--out-record",
            str(outside_record),
            "--apply-catalog",
            "--catalog",
            str(cat_copy),
        ],
    )
    assert res_out.exit_code == 2

    # 2. --apply-catalog inside repo writes Markdown record & updates eval_report without promoting
    rec_path = fake_repo / "docs" / "evaluations" / "2026-12-06-96gib-qwen35-vs-qwen4.md"
    res_ok = runner.invoke(
        cli_app,
        [
            "eval",
            "decide",
            "--tier",
            "96",
            "--baseline",
            "qwen3.5:35b-a3b-q8_0",
            "--candidate",
            "qwen4:35b-a3b",
            "--bakeoff",
            str(bo_path),
            "--out-record",
            str(rec_path),
            "--apply-catalog",
            "--catalog",
            str(cat_copy),
        ],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert rec_path.is_file()
    assert "INCONCLUSIVE" in res_ok.output
    updated_yaml = cat_copy.read_text(encoding="utf-8")
    assert "docs/evaluations/2026-12-06-96gib-qwen35-vs-qwen4.md" in updated_yaml

    # 3. --promote refused (exit 1) when verdict != promote
    res_refuse = runner.invoke(
        cli_app,
        [
            "eval",
            "decide",
            "--tier",
            "96",
            "--baseline",
            "qwen3.5:35b-a3b-q8_0",
            "--candidate",
            "qwen4:35b-a3b",
            "--bakeoff",
            str(bo_path),
            "--out-record",
            str(rec_path),
            "--promote",
            "--catalog",
            str(cat_copy),
        ],
    )
    assert res_refuse.exit_code == 1


def test_1l_t13_restore_drill_includes_ab_tables() -> None:
    drill_path = REPO_ROOT / "scripts" / "restore-drill.sh"
    res = subprocess.run(
        [
            "bash",
            "-c",
            f"source <(sed -n '/^DRILL_TABLES=(/,/^)/p' '{drill_path}'); "
            'printf "%s\\n" "${DRILL_TABLES[@]}"',
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    tables = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    assert "model_ab_trials" in tables
    assert "model_comparison_votes" in tables


@pytest.mark.asyncio
async def test_1l_edge_paths_for_bakeoff_judge_and_shadow_coverage(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Exercise digest bakeoff, error/timeout/interrupt, judge gates, and shadow skip/drift."""
    from smartrss.db.models import ItemTranscript
    from smartrss.domain.bakeoff import BakeoffCaseResult
    from smartrss.llm.bakeoff_runner import load_prompts_snapshot
    from smartrss.llm.judge_runner import format_case_result_for_judge

    # 1. Seed digest+transcript, trial vote (for --include-trial), and article items
    with bypass_sync_guard():
        async with session_factory() as session:
            # Empty DB export returns 0 cases cleanly
            empty_ds = await export_bakeoff_dataset(session)
            assert empty_ds.cases == []
            with pytest.raises(BakeoffValidationError):
                await export_bakeoff_dataset(session, max_num_ctx=1024)

            dig_feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://edge-dig.example/rss",
                title="Edge Podcast",
                status="active",
                content_kind="podcast",
            )
            art_feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://edge-art.example/rss",
                title="Edge Art",
                status="active",
                content_kind="article",
            )
            session.add_all([dig_feed, art_feed])
            await session.flush()

            art_item, art_base = await _seed_article_item(session, feed=art_feed, idx=1)
            now = datetime.now(UTC)
            dig_item = Item(
                id=uuid.uuid4(),
                feed_id=dig_feed.id,
                guid="edge-pod-1",
                raw_url="https://edge-dig.example/ep1",
                canonical_url="https://edge-dig.example/ep1",
                title="Podcast Episode 1",
                fetched_at=now,
                extraction_status="ok",
                extracted_text="Show notes",
                state="unread",
                read_state_updated_at=now,
                starred_updated_at=now,
            )
            session.add(dig_item)
            await session.flush()
            session.add(
                ItemTranscript(
                    id=uuid.uuid4(),
                    item_id=dig_item.id,
                    is_current=True,
                    source="publisher",
                    engine="publisher",
                    text="Transcript segment discussing databases and distributed consensus.",
                    segments=[
                        {
                            "start_ms": 0,
                            "end_ms": 60_000,
                            "text": (
                                "Transcript segment discussing databases and distributed consensus."
                            ),
                            "speaker": None,
                        }
                    ],
                    word_count=8,
                    char_count=68,
                    segment_count=1,
                )
            )
            session.add(
                ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=dig_item.id,
                    is_current=True,
                    status="completed",
                    model_name="qwen3.5:35b-a3b-q8_0",
                    num_ctx=8192,
                    digest_entries=[
                        {"entry_id": "S1", "headline": "Sponsor", "sponsored": True},
                        {
                            "entry_id": "E1",
                            "headline": "Consensus Deep Dive",
                            "source_excerpt": "Raft vs Paxos.",
                            "timestamp_seconds": 10,
                            "relevance_tier": 4,
                            "links": [{"domain": "raft.example"}],
                        },
                    ],
                )
            )

            # Seed trial + vote for --include-trial + calibration item
            cal_item, _ = await _seed_article_item(session, feed=art_feed, idx=9)
            session.add(
                FeedbackEvent(
                    id=uuid.uuid4(),
                    target_type="item",
                    target_id=cal_item.id,
                    feedback_type="thumbs_up",
                    reason_text="useful",
                    payload={"relevance_tier": 5},
                )
            )
            art_base.calibration_example_item_ids = [
                str(cal_item.id),
                "not-a-uuid",
                str(uuid.uuid4()),
            ]
            tr = ModelAbTrial(
                id=uuid.uuid4(),
                name="Edge Trial",
                status="active",
                baseline_model="qwen3.5:35b-a3b-q8_0",
                baseline_num_ctx=8192,
                candidate_model="qwen4:35b-a3b",
                candidate_num_ctx=8192,
                order_salt=secrets.token_hex(32),
            )
            session.add(tr)
            await session.flush()
            sh = ItemEnrichment(
                id=uuid.uuid4(),
                item_id=art_item.id,
                is_current=False,
                status="completed",
                model_name="qwen4:35b-a3b",
                num_ctx=8192,
                tldr="Shadow",
                takeaways=["a", "b"],
                depth_type="deep-dive",
                relevance_tier=4,
                trial_id=tr.id,
                baseline_enrichment_id=art_base.id,
            )
            session.add(sh)
            await session.flush()
            session.add(
                ModelComparisonVote(
                    id=uuid.uuid4(),
                    trial_id=tr.id,
                    item_id=art_item.id,
                    baseline_enrichment_id=art_base.id,
                    candidate_enrichment_id=sh.id,
                    presented_order="baseline_first",
                    winner="candidate",
                )
            )
            await session.commit()

        async with session_factory() as session:
            ds = await export_bakeoff_dataset(
                session, include_trial_id=tr.id, max_num_ctx=16384, calibration_mode="production"
            )
            assert any(c.case_kind == "digest" for c in ds.cases)
            live_prompts = await load_prompts_snapshot(session)

    # 2. BakeoffRunner: digest scoring, errors, sysfs peak memory, lock timeout, validation
    c0 = tmp_path / "card0" / "device"
    c0.mkdir(parents=True)
    (c0 / "mem_info_vram_total").write_text(str(96 * 2**30))
    (c0 / "mem_info_vram_used").write_text(str(10 * 2**30))
    (c0 / "mem_info_gtt_used").write_text(str(2 * 2**30))

    fail_mode = {"fail_chat": False}

    def bo_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            if body.get("keep_alive") == 0:
                return httpx.Response(200, json={"done": True})
            if fail_mode["fail_chat"]:
                return httpx.Response(500, text="boom")
            # Detect digest batch schema vs article schema
            fmt = body.get("format") or {}
            if "entries" in (fmt.get("properties") or {}):
                content = json.dumps(
                    {
                        "entries": [
                            {
                                "id": "E1",
                                "gist": "Raft consensus explanation.",
                                "tier": 4,
                                "why": "Strong systems content.",
                            }
                        ]
                    }
                )
            else:
                content = _ollama_enrichment_json()
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "done": True,
                    "prompt_eval_count": 200,
                    "eval_count": 50,
                    "prompt_eval_duration": 100_000_000,
                    "eval_duration": 250_000_000,
                    "message": {"role": "assistant", "content": content},
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://ollama:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0",
        LLM_NUM_CTX=8192,
        LLM_GPU_BUDGET_GIB=96.0,
    )

    async with LLMAdapter(cfg, transport=httpx.MockTransport(bo_handler)) as adapter:
        runner = BakeoffRunner(
            adapter,
            settings=cfg,
            engine=db_engine,
            session_factory=session_factory,
            sysfs_root=tmp_path,
        )
        # Empty models, embedding model, uninstalled model
        with pytest.raises(BakeoffValidationError):
            await runner.run(ds, models=[])
        with pytest.raises(BakeoffValidationError, match="embedding"):
            await runner.run(ds, models=["nomic-embed-text:latest"], exclusive_lock=True)
        with pytest.raises(BakeoffValidationError, match="not installed"):
            await runner.run(ds, models=["missing:7b"], exclusive_lock=True)

        # Successful run covering both article & digest cases + sysfs memory + live prompts
        rep_ok = await runner.run(
            ds,
            models=["qwen3.5:35b-a3b-q8_0", "qwen4:35b-a3b"],
            exclusive_lock=True,
            use_live_prompts=True,
            live_prompts=live_prompts,
        )
        assert rep_ok.completed is True
        dig_res = next(r for r in rep_ok.runs["qwen4:35b-a3b"].results if r.case_kind == "digest")
        assert dig_res.digest_id_contract is not None and dig_res.digest_id_contract.passed
        assert "Digest Entries:" in format_case_result_for_judge(dig_res)

        # HHEM scoring covering digest results too
        def hhem_ok(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/health":
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "model_id": HHEM_MODEL_ID,
                        "model_revision": HHEM_MODEL_REVISION,
                        "foundation_id": "google/flan-t5-base",
                        "foundation_revision": "7bcac572ce56db69c1ea7c8af255c5d7c9672fc2",
                        "device": "cpu",
                    },
                )
            n = len(json.loads(req.content)["pairs"])
            return httpx.Response(
                200,
                json={
                    "scores": [0.9] * n,
                    "model_id": HHEM_MODEL_ID,
                    "model_revision": HHEM_MODEL_REVISION,
                },
            )

        async with HhemClient(
            "http://eval-hhem:8180", transport=httpx.MockTransport(hhem_ok)
        ) as hc:
            scored_dig = await score_bakeoff_report_with_hhem(rep_ok, ds, hc)
            assert scored_dig.runs["qwen4:35b-a3b"].summary.hhem is not None

        # Error cases (article + digest error handling)
        fail_mode["fail_chat"] = True
        rep_err = await runner.run(
            ds, models=["qwen4:35b-a3b"], exclusive_lock=True, noise_floor=False
        )
        assert rep_err.runs["qwen4:35b-a3b"].summary.failed_cases == len(ds.cases)
        fail_mode["fail_chat"] = False

        # Exclusive lock timeout & max_duration abort
        async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as held:
            assert held is True
            rep_to = await runner.run(
                ds,
                models=["qwen4:35b-a3b"],
                exclusive_lock=True,
                lock_wait_seconds=0.05,
                lock_poll_interval=0.02,
            )
            assert rep_to.completed is False and rep_to.abort_reason == "lock_timeout"
            rep_coop_to = await runner.run(
                ds,
                models=["qwen3.5:35b-a3b-q8_0"],
                exclusive_lock=False,
                lock_wait_seconds=0.05,
                lock_poll_interval=0.02,
            )
            assert rep_coop_to.completed is False and rep_coop_to.abort_reason == "lock_timeout"

        rep_md = await runner.run(
            ds, models=["qwen4:35b-a3b"], exclusive_lock=True, max_duration_seconds=0.0
        )
        assert rep_md.completed is False and rep_md.abort_reason == "max_duration"

        # 3. JudgeRunner validation & edge branches (bad ctx, prompt mismatch, fit, lock timeout)
        jr = JudgeRunner(adapter, settings=cfg, engine=db_engine, session_factory=session_factory)
        with pytest.raises(JudgeValidationError, match="judge_num_ctx"):
            await jr.run(
                bakeoff_report=rep_ok,
                dataset=ds,
                baseline_model="qwen3.5:35b-a3b-q8_0",
                candidate_model="qwen4:35b-a3b",
                judge_num_ctx=1024,
            )
        bad_ds = ds.model_copy(
            update={
                "prompts_snapshot": ds.prompts_snapshot.model_copy(
                    update={"system_prompt_sha256": "mismatch"}
                )
            }
        )
        with pytest.raises(JudgeValidationError, match="SHA-256"):
            await jr.run(
                bakeoff_report=rep_ok,
                dataset=bad_ds,
                baseline_model="qwen3.5:35b-a3b-q8_0",
                candidate_model="qwen4:35b-a3b",
            )
        with pytest.raises(JudgeValidationError, match="not installed"):
            await jr.run(
                bakeoff_report=rep_ok,
                dataset=ds,
                baseline_model="qwen3.5:35b-a3b-q8_0",
                candidate_model="qwen4:35b-a3b",
                judge_model="missing-judge:120b",
            )
        with pytest.raises(JudgeValidationError, match="embedding"):
            await jr.run(
                bakeoff_report=rep_ok,
                dataset=ds,
                baseline_model="qwen3.5:35b-a3b-q8_0",
                candidate_model="qwen4:35b-a3b",
                judge_model="nomic-embed-text:latest",
            )
        with pytest.raises(JudgeValidationError, match="Baseline model"):
            await jr.run(
                bakeoff_report=rep_ok,
                dataset=ds,
                baseline_model="absent:1b",
                candidate_model="qwen4:35b-a3b",
                skip_install_check=True,
            )
        with pytest.raises(JudgeValidationError, match="Candidate model"):
            await jr.run(
                bakeoff_report=rep_ok,
                dataset=ds,
                baseline_model="qwen3.5:35b-a3b-q8_0",
                candidate_model="absent:1b",
                skip_install_check=True,
            )
        async with advisory_session_lock(db_engine, LOCK_LLM_SLOT):
            j_to = await jr.run(
                bakeoff_report=rep_ok,
                dataset=ds,
                baseline_model="qwen3.5:35b-a3b-q8_0",
                candidate_model="qwen4:35b-a3b",
                skip_install_check=True,
                lock_wait_seconds=0.05,
                lock_poll_interval=0.02,
            )
            assert j_to.completed is False and j_to.abort_reason == "lock_timeout"
        j_md = await jr.run(
            bakeoff_report=rep_ok,
            dataset=ds,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            skip_install_check=True,
            max_duration_seconds=0.0,
        )
        assert j_md.completed is False and j_md.abort_reason == "max_duration"
        fail_mode["fail_chat"] = True
        j_err = await jr.run(
            bakeoff_report=rep_ok,
            dataset=ds,
            baseline_model="qwen3.5:35b-a3b-q8_0",
            candidate_model="qwen4:35b-a3b",
            skip_install_check=True,
        )
        assert j_err.bakeoff_set_summary.failed_items >= 1
        fail_mode["fail_chat"] = False

    # 4. shadow_enrich_item skip paths (bad payload/UUID, inactive, non-article, drift, 404)
    async with LLMAdapter(cfg, transport=httpx.MockTransport(bo_handler)) as adapter:
        for idx_s, (payload, target_item_id, expected_out) in enumerate(
            [
                ({}, None, "skipped_invalid_payload"),
                ({"trial_id": "bad-uuid"}, art_item.id, "skipped_invalid_payload"),
                ({"trial_id": str(uuid.uuid4())}, art_item.id, "skipped_trial_inactive"),
                ({"trial_id": str(tr.id)}, dig_item.id, "skipped_non_article"),
                ({"trial_id": str(tr.id)}, art_item.id, "skipped_duplicate"),
            ]
        ):
            async with session_factory() as s:
                await enqueue_job(
                    s,
                    job_type=SHADOW_ENRICH_JOB_TYPE,
                    dedupe_key=f"edge-skip-{idx_s}",
                    item_id=target_item_id,
                    priority=120,
                    payload=payload,
                )
                await s.commit()
                job_s = await claim_next_job(
                    s, worker_id="w-edge", job_types=(SHADOW_ENRICH_JOB_TYPE,)
                )
                await s.commit()
            assert job_s is not None
            got = await run_shadow_enrich_item(
                session_factory,
                adapter,
                job=job_s,
                worker_id="w-edge",
                claimed_attempt=job_s.attempts,
                settings=cfg,
            )
            assert got == expected_out

        # Input drift skip (baseline mismatches trial) + post-I/O drift (paused mid-LLM)
        with bypass_sync_guard():
            async with session_factory() as s:
                drift_item, _ = await _seed_article_item(
                    s, feed=art_feed, idx=20, model_name="gemma4:26b"
                )
                sys_p = (
                    await s.execute(
                        sa.select(PromptConfig).where(
                            PromptConfig.is_active.is_(True),
                            PromptConfig.name == "enrichment_system",
                        )
                    )
                ).scalar_one_or_none()
                usr_p = (
                    await s.execute(
                        sa.select(PromptConfig).where(
                            PromptConfig.is_active.is_(True),
                            PromptConfig.name == "enrichment_user",
                        )
                    )
                ).scalar_one_or_none()
                post_item, post_base = await _seed_article_item(
                    s,
                    feed=art_feed,
                    idx=21,
                    prompt_config_id=(sys_p.id if sys_p else None),
                    user_prompt_config_id=(usr_p.id if usr_p else None),
                    interest_profile_version=1,
                )
                post_base.calibration_example_item_ids = [str(cal_item.id)]
                await s.commit()

        async with session_factory() as s:
            await enqueue_job(
                s,
                job_type=SHADOW_ENRICH_JOB_TYPE,
                dedupe_key="edge-drift",
                item_id=drift_item.id,
                priority=120,
                payload={"trial_id": str(tr.id)},
            )
            await s.commit()
            j_drift = await claim_next_job(
                s, worker_id="w-edge", job_types=(SHADOW_ENRICH_JOB_TYPE,)
            )
            await s.commit()
        assert j_drift is not None
        assert (
            await run_shadow_enrich_item(
                session_factory,
                adapter,
                job=j_drift,
                worker_id="w-edge",
                claimed_attempt=j_drift.attempts,
                settings=cfg,
            )
            == "skipped_input_drift"
        )

        # Post-I/O drift: pause trial during LLM call via hook
        async def _pause_trial_hook() -> None:
            async with session_factory() as s_hook:
                t_row = await s_hook.get(ModelAbTrial, tr.id)
                assert t_row is not None
                t_row.status = "paused"
                await s_hook.commit()

        async with session_factory() as s:
            await enqueue_job(
                s,
                job_type=SHADOW_ENRICH_JOB_TYPE,
                dedupe_key="edge-post-io",
                item_id=post_item.id,
                priority=120,
                payload={"trial_id": str(tr.id)},
            )
            await s.commit()
            j_post = await claim_next_job(
                s, worker_id="w-edge", job_types=(SHADOW_ENRICH_JOB_TYPE,)
            )
            await s.commit()
        assert j_post is not None
        assert (
            await run_shadow_enrich_item(
                session_factory,
                adapter,
                job=j_post,
                worker_id="w-edge",
                claimed_attempt=j_post.attempts,
                settings=cfg,
                before_post_io_hook=_pause_trial_hook,
            )
            == "skipped_post_io_drift"
        )

    # Candidate HTTP 404 (LLMModelNotFoundError) handled by execute_shadow_enrich_job_with_breaker
    def handler_404(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="model not found")

    async with session_factory() as s:
        t_row = await s.get(ModelAbTrial, tr.id)
        assert t_row is not None
        t_row.status = "active"
        t_row.consecutive_failures = 0
        await s.commit()
        await enqueue_job(
            s,
            job_type=SHADOW_ENRICH_JOB_TYPE,
            dedupe_key="edge-404",
            item_id=post_item.id,
            priority=120,
            payload={"trial_id": str(tr.id)},
        )
        await s.commit()
        j_404 = await claim_next_job(s, worker_id="w-edge", job_types=(SHADOW_ENRICH_JOB_TYPE,))
        await s.commit()
    assert j_404 is not None
    async with LLMAdapter(cfg, transport=httpx.MockTransport(handler_404)) as adapter404:
        res_404 = await execute_shadow_enrich_job_with_breaker(
            session_factory, adapter404, job=j_404, worker_id="w-edge", settings=cfg
        )
        assert res_404 == "candidate_failed"

    # Exercise format_case_result_for_judge on article with research_context
    art_res = BakeoffCaseResult(
        item_id=uuid.uuid4(),
        case_kind="article",
        feed_id=uuid.uuid4(),
        feed_title="F",
        title="T",
        tldr="Tldr",
        takeaways=["P1"],
        depth_type="deep-dive",
        relevance_tier=5,
        relevance_rationale="Good",
        research_context="Paper confirms.",
    )
    assert "Research Context:" in format_case_result_for_judge(art_res)

    # Judge helper coverage: truncation, canonical run fallback, env-only active model, does_not_fit
    from smartrss.domain.bakeoff import (
        BakeoffModelRun,
        BakeoffPassSummary,
        BakeoffReport,
    )
    from smartrss.domain.llm_catalog import load_catalog
    from smartrss.llm.judge_runner import _find_model_run, _truncate_for_token_budget
    from smartrss.worker.stages.shadow_enrich_item import (
        ActivePromptState,
        baseline_matches_trial_and_prompts,
    )

    assert _truncate_for_token_budget("", 100) == ""
    assert _truncate_for_token_budget("x" * 2000, 30) == "x" * 90

    cat = load_catalog()
    fake_run = BakeoffModelRun(
        model_name="qwen3.5:35b-a3b-q8_0",
        canonical_model_name="qwen3.5:35b-a3b-q8_0",
        num_ctx=8192,
        thinking_mode="think_false",
        results=[art_res],
        summary=BakeoffPassSummary(),
    )
    fake_rep = BakeoffReport(
        provenance=rep_ok.provenance,
        runs={"alias_key": fake_run},
    )
    assert _find_model_run(fake_rep, "qwen3.5:35b-a3b-q8_0", catalog=cat) is fake_run
    assert _find_model_run(fake_rep, "nonexistent:1b", catalog=cat) is None

    # JudgeRunner without session_factory resolves active prod model from env settings,
    # and rejects a judge model that does_not_fit the host GPU budget.
    def _big_judge_tags(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "huge-custom:200b",
                            "model": "huge-custom:200b",
                            "size": 140 * (1024**3),
                        }
                    ]
                },
            )
        return httpx.Response(200, json={})

    tight_cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://ollama:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0",
        LLM_NUM_CTX=8192,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    async with LLMAdapter(tight_cfg, transport=httpx.MockTransport(_big_judge_tags)) as fit_ad:
        runner_no_sf = JudgeRunner(fit_ad, settings=tight_cfg)
        assert await runner_no_sf._load_active_prod_model(catalog=cat) == "qwen3.5:35b-a3b-q8_0"
        with pytest.raises(JudgeValidationError, match="does not fit"):
            await runner_no_sf.run(
                bakeoff_report=fake_rep,
                dataset=ds,
                baseline_model="qwen3.5:35b-a3b-q8_0",
                candidate_model="qwen3.5:35b-a3b-q8_0",
                judge_model="huge-custom:200b",
                judge_num_ctx=16384,
            )

    # baseline_matches_trial_and_prompts mismatch branches
    async with session_factory() as s:
        t_row = await s.get(ModelAbTrial, tr.id)
        assert t_row is not None
        base_row = (
            await s.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == post_item.id,
                    ItemEnrichment.is_current.is_(True),
                )
            )
        ).scalar_one()
        ap = ActivePromptState(
            system_prompt_id=base_row.prompt_config_id,
            user_prompt_id=base_row.user_prompt_config_id,
            interest_profile_version=base_row.interest_profile_version,
            system_template="",
            user_template="",
            interest_profile_markdown="",
        )
        assert baseline_matches_trial_and_prompts(
            base_row,
            trial=t_row,
            active_prompts=ap,
            expected_feed_instructions_hash=base_row.feed_instructions_hash,
            env_num_ctx=8192,
            catalog=cat,
        )
        assert not baseline_matches_trial_and_prompts(
            base_row,
            trial=t_row,
            active_prompts=ActivePromptState(
                system_prompt_id=uuid.uuid4(),
                user_prompt_id=ap.user_prompt_id,
                interest_profile_version=ap.interest_profile_version,
                system_template="",
                user_template="",
                interest_profile_markdown="",
            ),
            expected_feed_instructions_hash=base_row.feed_instructions_hash,
            env_num_ctx=8192,
            catalog=cat,
        )
        assert not baseline_matches_trial_and_prompts(
            base_row,
            trial=t_row,
            active_prompts=ActivePromptState(
                system_prompt_id=ap.system_prompt_id,
                user_prompt_id=uuid.uuid4(),
                interest_profile_version=ap.interest_profile_version,
                system_template="",
                user_template="",
                interest_profile_markdown="",
            ),
            expected_feed_instructions_hash=base_row.feed_instructions_hash,
            env_num_ctx=8192,
            catalog=cat,
        )
        assert not baseline_matches_trial_and_prompts(
            base_row,
            trial=t_row,
            active_prompts=ActivePromptState(
                system_prompt_id=ap.system_prompt_id,
                user_prompt_id=ap.user_prompt_id,
                interest_profile_version=999,
                system_template="",
                user_template="",
                interest_profile_markdown="",
            ),
            expected_feed_instructions_hash=base_row.feed_instructions_hash,
            env_num_ctx=8192,
            catalog=cat,
        )
        bad_status = ItemEnrichment(
            item_id=post_item.id,
            is_current=False,
            status="failed",
            model_name=t_row.baseline_model,
            num_ctx=t_row.baseline_num_ctx,
        )
        assert not baseline_matches_trial_and_prompts(
            bad_status,
            trial=t_row,
            active_prompts=ap,
            expected_feed_instructions_hash=None,
            env_num_ctx=8192,
            catalog=cat,
        )

        # enqueue_shadow_enrich_batch when prod backlog >= threshold and when remaining quota <= 0
        t_row.status = "active"
        t_row.daily_shadow_quota = 1
        t_row.queue_pause_threshold = 1
        t_row.consecutive_failures = 2
        await enqueue_job(s, job_type="enrich_item", dedupe_key="edge-backlog-1", priority=50)
        await s.commit()
        assert await enqueue_shadow_enrich_batch(s) == 0

        await s.execute(sa.delete(Job).where(Job.dedupe_key == "edge-backlog-1"))
        t_row.queue_pause_threshold = 20
        await enqueue_job(
            s,
            job_type=SHADOW_ENRICH_JOB_TYPE,
            dedupe_key=f"shadow:{t_row.id}:quota-fill",
            item_id=post_item.id,
            priority=120,
            payload={"trial_id": str(t_row.id)},
        )
        await s.commit()
        assert await enqueue_shadow_enrich_batch(s) == 0

        # Claim the queued shadow job and run with fast heartbeat so heartbeat loop fires
        # and consecutive_failures (2) resets to 0 on completion.
        j_hb = await claim_next_job(s, worker_id="w-hb", job_types=(SHADOW_ENRICH_JOB_TYPE,))
        await s.commit()
    assert j_hb is not None

    async def _slow_ok_handler(req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.03)
        return httpx.Response(
            200,
            json={
                "model": "qwen4:35b-a3b",
                "done": True,
                "message": {
                    "role": "assistant",
                    "content": _ollama_enrichment_json(tier=4, tldr="Recovered shadow."),
                },
            },
        )

    async with LLMAdapter(cfg, transport=httpx.MockTransport(_slow_ok_handler)) as hb_adapter:
        res_hb = await execute_shadow_enrich_job_with_breaker(
            session_factory,
            hb_adapter,
            job=j_hb,
            worker_id="w-hb",
            settings=cfg,
            heartbeat_interval=0.01,
        )
        assert res_hb == "completed"

    # Verify consecutive_failures reset to 0, then pause trial and verify no-active-trial returns
    async with session_factory() as s:
        t_after = await s.get(ModelAbTrial, tr.id)
        assert t_after is not None and t_after.consecutive_failures == 0
        t_after.status = "paused"
        await s.commit()
        assert (
            await is_shadow_claiming_allowed(
                s, chat_breaker_open=False, chat_breaker_half_open=False
            )
        ) == (False, None)
        assert await enqueue_shadow_enrich_batch(s) == 0


@pytest.mark.asyncio
async def test_1l_llm_slot_daemon_and_run_once_shadow_burst_and_unload(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Exercise shadow_enrich_item burst & unload through both daemon loop and cron run-once."""
    import time

    from smartrss.worker.llm_slot import run_llm_daemon_loop, run_llm_once_slot

    with bypass_sync_guard():
        async with session_factory() as s:
            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://slot-shadow.example/rss",
                title="Slot Shadow Feed",
                status="active",
                content_kind="article",
            )
            s.add(feed)
            await s.flush()
            sys_p = (
                await s.execute(
                    sa.select(PromptConfig).where(
                        PromptConfig.is_active.is_(True),
                        PromptConfig.name == "enrichment_system",
                    )
                )
            ).scalar_one_or_none()
            usr_p = (
                await s.execute(
                    sa.select(PromptConfig).where(
                        PromptConfig.is_active.is_(True),
                        PromptConfig.name == "enrichment_user",
                    )
                )
            ).scalar_one_or_none()
            item_once, _ = await _seed_article_item(
                s,
                feed=feed,
                idx=1,
                prompt_config_id=(sys_p.id if sys_p else None),
                user_prompt_config_id=(usr_p.id if usr_p else None),
                interest_profile_version=1,
            )
            item_daemon, _ = await _seed_article_item(
                s,
                feed=feed,
                idx=2,
                prompt_config_id=(sys_p.id if sys_p else None),
                user_prompt_config_id=(usr_p.id if usr_p else None),
                interest_profile_version=1,
            )
            now = datetime.now(UTC)
            item_prod = Item(
                id=uuid.uuid4(),
                feed_id=feed.id,
                guid="slot-prod-1",
                raw_url="https://slot-shadow.example/prod1",
                canonical_url="https://slot-shadow.example/prod1",
                title="Prod Item For Unload Check",
                fetched_at=now,
                extraction_status="ok",
                extracted_text="PostgreSQL streaming IO improves scan latency significantly.",
                state="unread",
                read_state_updated_at=now,
                starred_updated_at=now,
            )
            s.add(item_prod)
            trial = ModelAbTrial(
                id=uuid.uuid4(),
                name="slot-burst-trial",
                status="active",
                baseline_model="qwen3.5:35b-a3b-q8_0",
                baseline_num_ctx=8192,
                candidate_model="qwen4:35b-a3b",
                candidate_num_ctx=8192,
                daily_shadow_quota=10,
                queue_pause_threshold=20,
                order_salt=secrets.token_hex(32),
                started_at=now,
                created_at=now,
                updated_at=now,
            )
            s.add(trial)
            await s.commit()

    unloaded_models: list[str] = []
    chat_models_seen: list[str] = []

    def slot_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            if body.get("keep_alive") == 0:
                unloaded_models.append(str(body.get("model", "")))
                return httpx.Response(200, json={"done": True})
            chat_models_seen.append(str(body.get("model", "")))
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "done": True,
                    "message": {
                        "role": "assistant",
                        "content": _ollama_enrichment_json(tier=4, tldr="Slot shadow TL;DR."),
                    },
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://ollama:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0",
        LLM_NUM_CTX=8192,
        LLM_GPU_BUDGET_GIB=96.0,
        LLM_EMBED_MODEL="",
    )

    # 1. Cron run-once: shadow job unloads prod model, runs candidate, then prod job unloads cand
    async with session_factory() as s:
        await enqueue_job(
            s,
            job_type=SHADOW_ENRICH_JOB_TYPE,
            dedupe_key=f"shadow:{trial.id}:{item_once.id}",
            item_id=item_once.id,
            priority=120,
            payload={"trial_id": str(trial.id)},
        )
        await s.commit()

    async with LLMAdapter(cfg, transport=httpx.MockTransport(slot_handler)) as adapter:
        io_done = asyncio.Event()
        io_done.set()
        await run_llm_once_slot(
            db_engine,
            session_factory,
            adapter,
            worker_id="w-once",
            deadline=time.monotonic() + 30.0,
            work_changed=asyncio.Event(),
            io_done=io_done,
            settings=cfg,
            allowed_job_types=(SHADOW_ENRICH_JOB_TYPE, "enrich_item"),
        )
        assert "qwen3.5:35b-a3b-q8_0" in unloaded_models
        assert "qwen4:35b-a3b" in chat_models_seen

        # Run-once shadow followed by prod enrich_item unloads candidate
        async with session_factory() as s:
            await enqueue_job(
                s,
                job_type=SHADOW_ENRICH_JOB_TYPE,
                dedupe_key=f"shadow:{trial.id}:daemon-first",
                item_id=item_daemon.id,
                priority=10,
                payload={"trial_id": str(trial.id)},
            )
            await enqueue_job(
                s,
                job_type="enrich_item",
                dedupe_key=f"enrich:{item_prod.id}",
                item_id=item_prod.id,
                priority=50,
            )
            await s.commit()

        unloaded_models.clear()
        await run_llm_once_slot(
            db_engine,
            session_factory,
            adapter,
            worker_id="w-once-2",
            deadline=time.monotonic() + 30.0,
            work_changed=asyncio.Event(),
            io_done=io_done,
            settings=cfg,
            allowed_job_types=(SHADOW_ENRICH_JOB_TYPE, "enrich_item"),
        )
        assert "qwen3.5:35b-a3b-q8_0" in unloaded_models
        assert "qwen4:35b-a3b" in unloaded_models

        # 2. Daemon run_llm_daemon_loop: shadow job followed by prod enrich_item unloads both ways
        with bypass_sync_guard():
            async with session_factory() as s:
                item_d2, _ = await _seed_article_item(
                    s,
                    feed=feed,
                    idx=3,
                    prompt_config_id=(sys_p.id if sys_p else None),
                    user_prompt_config_id=(usr_p.id if usr_p else None),
                    interest_profile_version=1,
                )
                item_p2 = Item(
                    id=uuid.uuid4(),
                    feed_id=feed.id,
                    guid="slot-prod-2",
                    raw_url="https://slot-shadow.example/prod2",
                    canonical_url="https://slot-shadow.example/prod2",
                    title="Prod Item 2 For Daemon Unload",
                    fetched_at=now,
                    extraction_status="ok",
                    extracted_text="Linux io_uring zero-copy improves throughput.",
                    state="unread",
                    read_state_updated_at=now,
                    starred_updated_at=now,
                )
                s.add(item_p2)
                await s.commit()
                await enqueue_job(
                    s,
                    job_type=SHADOW_ENRICH_JOB_TYPE,
                    dedupe_key=f"shadow:{trial.id}:{item_d2.id}",
                    item_id=item_d2.id,
                    priority=10,
                    payload={"trial_id": str(trial.id)},
                )
                await enqueue_job(
                    s,
                    job_type="enrich_item",
                    dedupe_key=f"enrich:{item_p2.id}",
                    item_id=item_p2.id,
                    priority=50,
                )
                await s.commit()

        unloaded_models.clear()
        stop_ev = asyncio.Event()
        claims = 0

        async def _stop_after_two() -> None:
            nonlocal claims
            claims += 1
            if claims > 2:
                stop_ev.set()

        await run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter,
            worker_id="w-daemon",
            stop=stop_ev,
            settings=cfg,
            idle_poll_seconds=0.05,
            before_claim_hook=_stop_after_two,
        )
        assert "qwen3.5:35b-a3b-q8_0" in unloaded_models
        assert "qwen4:35b-a3b" in unloaded_models
