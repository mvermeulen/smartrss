"""Real-PG16 integration regression tests for Milestone 1l review findings (EV-01..EV-17)."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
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
from tests.integration.test_1l_model_evaluation import (
    _make_ollama_tags_payload,
    _ollama_enrichment_json,
    _seed_article_item,
)

from smartrss.api.app import create_app
from smartrss.config import Settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    Item,
    ItemEnrichment,
    Job,
    ModelAbTrial,
    PromptConfig,
)
from smartrss.db.sync_log import bypass_sync_guard
from smartrss.domain.bakeoff import (
    BakeoffCase,
    BakeoffDataset,
    BakeoffDigestEntryInput,
    BakeoffPromptsSnapshot,
    compute_blind_order,
)
from smartrss.domain.evaluation import text_sha256
from smartrss.jobs.metrics import query_metrics_summary
from smartrss.jobs.queue import claim_next_job, enqueue_job
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.bakeoff_runner import BakeoffRunner, export_bakeoff_dataset
from smartrss.llm.judge_runner import JudgeRunner
from smartrss.llm.prompts import (
    DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
    DEFAULT_ENRICHMENT_USER_TEMPLATE,
)
from smartrss.security.auth import create_pairing_code, redeem_pairing_code
from smartrss.worker.llm_slot import run_llm_daemon_loop, run_llm_once_slot
from smartrss.worker.scheduler import run_scheduler_tick
from smartrss.worker.stages.shadow_enrich_item import (
    SHADOW_ENRICH_JOB_TYPE,
    enqueue_shadow_enrich_batch,
    execute_shadow_enrich_job_with_breaker,
    run_shadow_enrich_item,
)


def _find_item_id_for_order(salt: str, wanted_order: str) -> uuid.UUID:
    for _ in range(256):
        cand = uuid.uuid4()
        if compute_blind_order(salt, cand) == wanted_order:
            return cand
    raise AssertionError(f"Could not generate UUID for order {wanted_order}")


# ---------------------------------------------------------------------------
# EV-02 (cold peak memory delta) + EV-04 (third-model /api/ps unload) + EV-11
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ev02_ev04_ev11_exclusive_cold_peak_memory_third_model_unload_and_dataset_sha(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EV-02 + EV-04 + EV-11: Delayed sysfs drop after /api/ps unload yields exact cold deltas."""
    with bypass_sync_guard():
        async with session_factory() as s:
            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://ev02.example/rss",
                title="EV02 Feed",
                status="active",
            )
            s.add(feed)
            await s.flush()
            await _seed_article_item(s, feed=feed, idx=1)
            await s.commit()
        async with session_factory() as s:
            ds = await export_bakeoff_dataset(s, max_num_ctx=16384)

    # Fake AMD sysfs: base idle is 10 GiB; starts at 40 GiB because active + third model are loaded
    dev = tmp_path / "card0" / "device"
    dev.mkdir(parents=True)
    (dev / "mem_info_vram_total").write_text(str(96 * 2**30))
    (dev / "mem_info_gtt_used").write_text("0")

    def _set_vram_gib(gib: float) -> None:
        (dev / "mem_info_vram_used").write_text(str(int(gib * 2**30)))

    _set_vram_gib(40.0)
    # Third model gemma4:26b AND active baseline qwen3.5:35b-a3b-q8_0 initially loaded
    ps_loaded: set[str] = {"qwen3.5:35b-a3b-q8_0", "gemma4:26b"}
    pending_unload_polls = 0
    pending_sysfs_reclaim_reads = 0
    unloaded_calls: list[str] = []

    from smartrss.llm import bakeoff_runner as _bo_mod

    _orig_detect_sysfs = _bo_mod.detect_sysfs_vram_plus_gtt_used_gib

    def _lagging_detect_sysfs(*, sysfs_root: Path | None = None) -> float | None:
        nonlocal pending_sysfs_reclaim_reads
        # Simulate real amdgpu kernel lag: /api/ps empties BEFORE VRAM pages drop in sysfs!
        if pending_sysfs_reclaim_reads > 0:
            pending_sysfs_reclaim_reads -= 1
            if pending_sysfs_reclaim_reads == 0:
                _set_vram_gib(10.0)
        return _orig_detect_sysfs(sysfs_root=sysfs_root)

    monkeypatch.setattr(_bo_mod, "detect_sysfs_vram_plus_gtt_used_gib", _lagging_detect_sysfs)

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal pending_unload_polls, pending_sysfs_reclaim_reads
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/ps":
            # Simulate asynchronous unload: /api/ps clears, THEN sysfs drops 2 reads later!
            if pending_unload_polls > 0:
                pending_unload_polls -= 1
                if pending_unload_polls == 0:
                    ps_loaded.clear()
                    pending_sysfs_reclaim_reads = 2
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": m,
                            "size_vram": int((35.0 if "35b-a3b-q8" in m else 22.0) * 2**30),
                        }
                        for m in sorted(ps_loaded)
                    ]
                },
            )
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            model = body["model"]
            if body.get("keep_alive") == 0:
                unloaded_calls.append(model)
                # Asynchronous: do NOT clear VRAM yet; wait for /api/ps poll!
                pending_unload_polls = 2
                return httpx.Response(200, json={"done": True})
            ps_loaded.add(model)
            model_gib = 35.0 if "35b-a3b-q8" in model else 22.0
            _set_vram_gib(10.0 + model_gib)
            return httpx.Response(
                200,
                json={
                    "model": model,
                    "done": True,
                    "load_duration": 12_000_000_000,
                    "prompt_eval_count": 200,
                    "eval_count": 50,
                    "prompt_eval_duration": 100_000_000,
                    "eval_duration": 200_000_000,
                    "message": {"role": "assistant", "content": _ollama_enrichment_json()},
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
            sysfs_settle_poll_interval=0.01,
        )
        rep = await runner.run(
            ds,
            models=["qwen3.5:35b-a3b-q8_0", "qwen4:35b-a3b"],
            exclusive_lock=True,
            noise_floor=True,
        )
        # EV-04: Both active baseline AND third model gemma4:26b unloaded before baseline started
        assert "gemma4:26b" in unloaded_calls
        assert "qwen3.5:35b-a3b-q8_0" in unloaded_calls
        # EV-02: Clean sysfs delta == exact model footprint for BOTH baseline and candidate!
        b_sum = rep.runs["qwen3.5:35b-a3b-q8_0"].summary
        c_sum = rep.runs["qwen4:35b-a3b"].summary
        assert b_sum.peak_memory_source == "sysfs_vram_plus_gtt"
        assert b_sum.peak_memory_gib == 35.0
        assert b_sum.load_time_ms == 12_000
        assert c_sum.peak_memory_source == "sysfs_vram_plus_gtt"
        assert c_sum.peak_memory_gib == 22.0
        assert c_sum.load_time_ms == 12_000
        # EV-11 + EV-01 provenance populated
        assert rep.provenance.dataset_sha256 is not None
        assert len(rep.provenance.dataset_sha256) == 64
        assert rep.provenance.gpu_budget_gib == 96.0

        # EV-02 #3: Cooperative mode NEVER reports raw sysfs card total (uses ollama_ps instead)
        _set_vram_gib(80.0)
        ps_loaded.clear()
        ps_loaded.add("qwen3.5:35b-a3b-q8_0")
        coop_rep = await runner.run(
            ds,
            models=["qwen3.5:35b-a3b-q8_0"],
            exclusive_lock=False,
            noise_floor=False,
        )
        coop_sum = coop_rep.runs["qwen3.5:35b-a3b-q8_0"].summary
        assert coop_sum.peak_memory_source == "ollama_ps"
        assert coop_sum.peak_memory_gib == 35.0

        # EV-04 + EV-01: JudgeRunner unloads third model from /api/ps and records bakeoff SHA
        ps_loaded.clear()
        ps_loaded.add("gemma4:26b")
        unloaded_calls.clear()
        j_unloads: list[str] = []

        def judge_handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/tags":
                return httpx.Response(200, json=_make_ollama_tags_payload())
            if req.url.path == "/api/ps":
                return httpx.Response(
                    200,
                    json={"models": [{"name": m} for m in sorted(ps_loaded)]},
                )
            if req.url.path == "/api/chat":
                body = json.loads(req.content)
                if body.get("keep_alive") == 0:
                    j_unloads.append(body["model"])
                    ps_loaded.discard(body["model"])
                    return httpx.Response(200, json={"done": True})
                return httpx.Response(
                    200,
                    json={
                        "model": body["model"],
                        "done": True,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "faithfulness_winner": "A",
                                    "usefulness_winner": "A",
                                    "overall_winner": "A",
                                    "rationale": "Summary A is better.",
                                }
                            ),
                        },
                    },
                )
            return httpx.Response(404)

        async with LLMAdapter(cfg, transport=httpx.MockTransport(judge_handler)) as j_ad:
            jrunner = JudgeRunner(
                j_ad, settings=cfg, engine=db_engine, session_factory=session_factory
            )
            jrep = await jrunner.run(
                bakeoff_report=rep,
                dataset=ds,
                baseline_model="qwen3.5:35b-a3b-q8_0",
                candidate_model="qwen4:35b-a3b",
                judge_model="qwen3.5:122b",
                judge_num_ctx=8192,
                bakeoff_report_sha256="9" * 64,
            )
            assert "gemma4:26b" in j_unloads
            assert jrep.bakeoff_report_sha256 == "9" * 64


# ---------------------------------------------------------------------------
# EV-04: llm_slot unloads shadow candidate when once-slot exits & daemon idles
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ev04_llm_slot_unloads_shadow_candidate_on_once_exit_and_daemon_idle(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """EV-04: Both run_llm_once_slot exit and run_llm_daemon_loop idle unload shadow candidate."""
    with bypass_sync_guard():
        async with session_factory() as s:
            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://ev04.example/rss",
                title="EV04 Feed",
                status="active",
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
            item1, _ = await _seed_article_item(
                s,
                feed=feed,
                idx=1,
                prompt_config_id=(sys_p.id if sys_p else None),
                user_prompt_config_id=(usr_p.id if usr_p else None),
                interest_profile_version=1,
            )
            item2, _ = await _seed_article_item(
                s,
                feed=feed,
                idx=2,
                prompt_config_id=(sys_p.id if sys_p else None),
                user_prompt_config_id=(usr_p.id if usr_p else None),
                interest_profile_version=1,
            )
            now = datetime.now(UTC)
            trial = ModelAbTrial(
                id=uuid.uuid4(),
                name="ev04-trial",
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

    unloads: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            if body.get("keep_alive") == 0:
                unloads.append(str(body["model"]))
                return httpx.Response(200, json={"done": True})
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "done": True,
                    "message": {"role": "assistant", "content": _ollama_enrichment_json()},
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
    async with LLMAdapter(cfg, transport=httpx.MockTransport(handler)) as adapter:
        # 1. Once-slot ending on a shadow job MUST unload candidate before returning
        async with session_factory() as s:
            await enqueue_job(
                s,
                job_type=SHADOW_ENRICH_JOB_TYPE,
                dedupe_key=f"shadow:{trial.id}:{item1.id}",
                item_id=item1.id,
                priority=120,
                payload={"trial_id": str(trial.id)},
            )
            await s.commit()
        io_done = asyncio.Event()
        io_done.set()
        await run_llm_once_slot(
            db_engine,
            session_factory,
            adapter,
            worker_id="w-ev04-once",
            deadline=time.monotonic() + 15.0,
            work_changed=asyncio.Event(),
            io_done=io_done,
            settings=cfg,
            allowed_job_types=(SHADOW_ENRICH_JOB_TYPE,),
        )
        assert "qwen4:35b-a3b" in unloads

        # 2. Daemon loop going idle after a shadow job MUST unload candidate
        unloads.clear()
        async with session_factory() as s:
            await enqueue_job(
                s,
                job_type=SHADOW_ENRICH_JOB_TYPE,
                dedupe_key=f"shadow:{trial.id}:{item2.id}",
                item_id=item2.id,
                priority=120,
                payload={"trial_id": str(trial.id)},
            )
            await s.commit()

        stop_ev = asyncio.Event()
        cycles = 0
        unloaded_before_stop = False

        async def _stop_after_idle() -> None:
            nonlocal cycles, unloaded_before_stop
            cycles += 1
            if cycles >= 3:
                unloaded_before_stop = "qwen4:35b-a3b" in unloads
                stop_ev.set()

        await run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter,
            worker_id="w-ev04-daemon",
            stop=stop_ev,
            settings=cfg,
            idle_poll_seconds=0.02,
            before_claim_hook=_stop_after_idle,
        )
        assert unloaded_before_stop is True
        assert "qwen4:35b-a3b" in unloads


# ---------------------------------------------------------------------------
# EV-05: Digest bake-off overflow recovery (recursive batch split)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ev05_digest_bakeoff_overflow_recovery_splits_batch_and_passes_id_contract(
    db_engine: AsyncEngine,
) -> None:
    """EV-05: Digest batch hitting LLMContextLengthError halves recursively and passes contract."""
    assert db_engine is not None
    now = datetime.now(UTC)
    profile = "Systems engineering"
    ds = BakeoffDataset(
        exported_at=now,
        source="fixture",
        seed=1,
        calibration_mode="off",
        supported_max_num_ctx=8192,
        prompts_snapshot=BakeoffPromptsSnapshot(
            system_prompt_sha256=text_sha256(DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE),
            system_template=DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
            user_prompt_sha256=text_sha256(DEFAULT_ENRICHMENT_USER_TEMPLATE),
            user_template=DEFAULT_ENRICHMENT_USER_TEMPLATE,
            interest_profile_sha256=text_sha256(profile),
            interest_profile_markdown=profile,
        ),
        cases=[
            BakeoffCase(
                case_kind="digest",
                item_id=uuid.uuid4(),
                feed_id=uuid.uuid4(),
                feed_title="Long Digest",
                content_kind="digest",
                title="Big Issue",
                raw_url="https://digest.example/big",
                canonical_url="https://digest.example/big",
                fetched_at=now,
                digest_entries_input=[
                    BakeoffDigestEntryInput(
                        entry_id=f"E{i}",
                        ordinal=i,
                        headline=f"Story {i}",
                        source_excerpt=f"Excerpt for story {i}.",
                    )
                    for i in range(1, 5)
                ],
            )
        ],
    )

    batch_sizes_seen: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            if body.get("keep_alive") == 0:
                return httpx.Response(200, json={"done": True})
            user_msg = body["messages"][-1]["content"]
            present_ids = [f"E{i}" for i in range(1, 5) if f"[E{i}]" in user_msg]
            batch_sizes_seen.append(len(present_ids))
            if len(present_ids) > 2:
                return httpx.Response(
                    400,
                    json={
                        "error": (
                            "request (12775 tokens) exceeds the available "
                            "context size (8192 tokens)"
                        )
                    },
                )
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "done": True,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "entries": [
                                    {
                                        "id": eid,
                                        "gist": f"Gist for {eid}.",
                                        "tier": 4,
                                        "why": "Relevant.",
                                    }
                                    for eid in present_ids
                                ]
                            }
                        ),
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
        runner = BakeoffRunner(adapter, settings=cfg)
        rep = await runner.run(
            ds,
            models=["qwen3.5:35b-a3b-q8_0"],
            exclusive_lock=False,
            noise_floor=False,
        )
        res = rep.runs["qwen3.5:35b-a3b-q8_0"].results[0]
        assert batch_sizes_seen == [4, 2, 2]
        assert res.error is None
        assert res.digest_id_contract is not None and res.digest_id_contract.passed is True
        assert sorted(res.digest_entry_tiers.keys()) == ["E1", "E2", "E3", "E4"]


# ---------------------------------------------------------------------------
# EV-06 (bounded retries & unexpected error) + EV-13 (CHECK error) + EV-16 (SQL model filter)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ev06_ev13_ev16_shadow_bounded_failures_integrity_and_sql_filter(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EV-06 + EV-13 + EV-16: unexpected error bounded, CHECK error re-raised, SQL model filter."""
    with bypass_sync_guard():
        async with session_factory() as s:
            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://ev06.example/rss",
                title="EV06 Feed",
                status="active",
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
            # EV-16: 1 older eligible item (qwen3.5) behind 210 newer wrong-model items (gemma4)
            now_ref = datetime.now(UTC)
            old_ts = now_ref - timedelta(hours=10)
            elig_item, _ = await _seed_article_item(
                s,
                feed=feed,
                idx=1,
                model_name="qwen3.5:35b-a3b-q8_0",
                prompt_config_id=(sys_p.id if sys_p else None),
                user_prompt_config_id=(usr_p.id if usr_p else None),
                interest_profile_version=1,
            )
            elig_item.fetched_at = old_ts
            for i in range(210):
                wrong_item, _ = await _seed_article_item(
                    s,
                    feed=feed,
                    idx=10 + i,
                    model_name="gemma4:26b",
                    prompt_config_id=(sys_p.id if sys_p else None),
                    user_prompt_config_id=(usr_p.id if usr_p else None),
                    interest_profile_version=1,
                )
                wrong_item.fetched_at = now_ref - timedelta(minutes=i + 1)
            now = datetime.now(UTC)
            trial = ModelAbTrial(
                id=uuid.uuid4(),
                name="ev06-trial",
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

    # EV-16: SQL model filter finds the 1 eligible older item despite 210 newer wrong-model items!
    async with session_factory() as s:
        enq = await enqueue_shadow_enrich_batch(s)
        await s.commit()
        assert enq == 1
        job = await claim_next_job(s, worker_id="w-ev06", job_types=(SHADOW_ENRICH_JOB_TYPE,))
        await s.commit()
    assert job is not None and job.item_id == elig_item.id

    # EV-06: Unexpected RuntimeError counts as candidate failure & exhausts bounded retries (2)
    async def _boom(*_a: Any, **_kw: Any) -> str:
        raise RuntimeError("unexpected bug in shadow stage")

    monkeypatch.setattr(
        "smartrss.worker.stages.shadow_enrich_item.run_shadow_enrich_item",
        _boom,
    )
    cfg = Settings(LLM_RUNTIME="ollama", LLM_BASE_URL="http://ollama:11434")
    async with LLMAdapter(cfg, transport=httpx.MockTransport(lambda _r: httpx.Response(200))) as ad:
        res1 = await execute_shadow_enrich_job_with_breaker(
            session_factory, ad, job=job, worker_id="w-ev06", settings=cfg
        )
        assert res1 == "candidate_failed"

        # Claim attempt 2 immediately and fail again -> terminal 'failed'
        async with session_factory() as s:
            j_retry = await s.get(Job, job.id)
            assert j_retry is not None and j_retry.status == "queued"
            j_retry.run_after = datetime.now(UTC) - timedelta(seconds=1)
            await s.commit()
            job2 = await claim_next_job(s, worker_id="w-ev06", job_types=(SHADOW_ENRICH_JOB_TYPE,))
            await s.commit()
        assert job2 is not None and job2.id == job.id
        res2 = await execute_shadow_enrich_job_with_breaker(
            session_factory, ad, job=job2, worker_id="w-ev06", settings=cfg
        )
        assert res2 == "candidate_failed"

    async with session_factory() as s:
        tr_after = await s.get(ModelAbTrial, trial.id)
        assert tr_after is not None and tr_after.consecutive_failures == 2
        j_after = await s.get(Job, job.id)
        assert j_after is not None and j_after.status == "failed"
        # Next tick MUST NOT re-enqueue the terminally failed item for this trial!
        assert await enqueue_shadow_enrich_batch(s) == 0

    # EV-13: Non-duplicate IntegrityError (CHECK violation 23514) is NOT swallowed!
    monkeypatch.undo()
    async with session_factory() as s:
        # Enqueue a fresh job with a different dedupe key and force a CHECK violation via flush mock
        await enqueue_job(
            s,
            job_type=SHADOW_ENRICH_JOB_TYPE,
            dedupe_key=f"shadow:{trial.id}:ev13-check",
            item_id=elig_item.id,
            priority=120,
            payload={"trial_id": str(trial.id)},
        )
        await s.commit()
        j_ev13 = await claim_next_job(s, worker_id="w-ev13", job_types=(SHADOW_ENRICH_JOB_TYPE,))
        await s.commit()
    assert j_ev13 is not None

    orig_flush = AsyncSession.flush

    async def _check_violation_flush(self: AsyncSession, *args: Any, **kwargs: Any) -> None:
        for obj in self.new:
            if isinstance(obj, ItemEnrichment) and obj.trial_id is not None:

                class _FakeOrig(Exception):
                    sqlstate = "23514"

                raise IntegrityError("INSERT", {}, _FakeOrig("check violation"))
        return await orig_flush(self, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "flush", _check_violation_flush)
    ok_resp = httpx.Response(
        200,
        json={
            "model": "qwen4:35b-a3b",
            "done": True,
            "message": {"role": "assistant", "content": _ollama_enrichment_json()},
        },
    )
    async with LLMAdapter(cfg, transport=httpx.MockTransport(lambda _r: ok_resp)) as ad_ok:
        with pytest.raises(IntegrityError):
            await run_shadow_enrich_item(
                session_factory,
                ad_ok,
                job=j_ev13,
                worker_id="w-ev13",
                claimed_attempt=j_ev13.attempts,
                settings=cfg,
            )


# ---------------------------------------------------------------------------
# EV-07: Migration 0012 downgrade deletes shadow rows before dropping columns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ev07_migration_0012_downgrade_deletes_shadow_rows(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """EV-07: Downgrading 0012 removes shadow rows so they never become ordinary history rows."""
    db_url = str(db_engine.url.render_as_string(hide_password=False))
    alembic_cfg = make_alembic_config(db_url)

    shadow_id = uuid.uuid4()
    with bypass_sync_guard():
        async with session_factory() as s:
            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://ev07.example/rss",
                title="EV07 Feed",
                status="active",
            )
            s.add(feed)
            await s.flush()
            item, base_enr = await _seed_article_item(s, feed=feed, idx=1)
            now = datetime.now(UTC)
            trial = ModelAbTrial(
                id=uuid.uuid4(),
                name="ev07-trial",
                status="active",
                baseline_model="qwen3.5:35b-a3b-q8_0",
                baseline_num_ctx=8192,
                candidate_model="qwen4:35b-a3b",
                candidate_num_ctx=8192,
                order_salt=secrets.token_hex(32),
                started_at=now,
                created_at=now,
                updated_at=now,
            )
            s.add(trial)
            await s.flush()
            s.add(
                ItemEnrichment(
                    id=shadow_id,
                    item_id=item.id,
                    is_current=False,
                    status="completed",
                    model_name="qwen4:35b-a3b",
                    num_ctx=8192,
                    tldr="Shadow row to purge on downgrade.",
                    takeaways=["T1", "T2"],
                    depth_type="deep-dive",
                    relevance_tier=4,
                    relevance_rationale="R.",
                    trial_id=trial.id,
                    baseline_enrichment_id=base_enr.id,
                )
            )
            await s.commit()

    await db_engine.dispose()
    try:
        alembic_command.downgrade(alembic_cfg, "0011_milestone_1k_model_settings")
        async with db_engine.connect() as conn:
            shadow_cnt = (
                await conn.execute(
                    sa.text("SELECT COUNT(*) FROM item_enrichments WHERE id = :sid"),
                    {"sid": shadow_id},
                )
            ).scalar_one()
            base_cnt = (
                await conn.execute(
                    sa.text("SELECT COUNT(*) FROM item_enrichments WHERE id = :bid"),
                    {"bid": base_enr.id},
                )
            ).scalar_one()
            assert shadow_cnt == 0
            assert base_cnt == 1
    finally:
        await db_engine.dispose()
        alembic_command.upgrade(alembic_cfg, "head")


# ---------------------------------------------------------------------------
# EV-08: Scheduler tick isolates shadow enqueue failure inside a savepoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ev08_scheduler_tick_isolates_shadow_enqueue_in_savepoint(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EV-08: An error in enqueue_shadow_enrich_batch does not roll back due poll_feed dispatch."""
    with bypass_sync_guard():
        async with session_factory() as s:
            feed = Feed(
                id=uuid.uuid4(),
                feed_url="https://ev08.example/rss",
                title="EV08 Due Feed",
                status="active",
                next_fetch_at=datetime.now(UTC) - timedelta(minutes=5),
            )
            s.add(feed)
            await s.commit()

    async def _fail_shadow(session: AsyncSession) -> int:
        # Execute a failing SQL statement to poison the subtransaction, then raise
        await session.execute(sa.text("SELECT 1/0"))
        return 0

    monkeypatch.setattr("smartrss.worker.scheduler.enqueue_shadow_enrich_batch", _fail_shadow)

    async with session_factory() as s:
        res = await run_scheduler_tick(s, include_hourly_expire=False)
        await s.commit()
        assert res is not None and res.poll_jobs_enqueued == 1

    async with session_factory() as s:
        poll_cnt = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(Job)
                .where(Job.job_type == "poll_feed", Job.feed_id == feed.id)
            )
        ).scalar_one()
        assert poll_cnt == 1


# ---------------------------------------------------------------------------
# EV-03 + EV-09: Missing matrix rows, both blind orders, resume 409, SIGTERM,
#                D10 bootstrap/re-enrich-estimate/readiness_lag_ms, eval.py >= 90%
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ev03_ev09_missing_matrix_rows_eval_api_coverage_and_d10_exclusions(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """EV-03 + EV-09: Resume guard, both blind orders, votes, SIGTERM, D10 & eval.py >= 90%."""
    fail_runtime = {"down": False}

    def ollama_handler(req: httpx.Request) -> httpx.Response:
        if fail_runtime["down"]:
            return httpx.Response(503, text="runtime down")
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/show":
            return httpx.Response(200, json={"model_info": {}})
        if req.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            if body.get("keep_alive") == 0:
                return httpx.Response(200, json={"done": True})
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "done": True,
                    "message": {"role": "assistant", "content": _ollama_enrichment_json()},
                },
            )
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

    async with session_factory() as s:
        pair = await create_pairing_code(s, device_name="EV03 Device")
        await s.commit()
    async with session_factory() as s:
        paired = await redeem_pairing_code(
            s, raw_code=pair.code, device_name="EV03 Device", platform="ubuntu"
        )
        await s.commit()
    headers = {"Authorization": f"Bearer {paired.bearer_token}", "Host": "localhost:8080"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost:8080"
    ) as client:
        # 1. Validation & error branches on POST /trials
        assert (
            await client.post(
                "/api/v1/eval/trials", headers=headers, json={"candidate_model": ".."}
            )
        ).status_code == 422
        assert (
            await client.post(
                "/api/v1/eval/trials",
                headers=headers,
                json={"candidate_model": "qwen4:35b-a3b", "notes": "x" * 501},
            )
        ).status_code == 422
        # Uninstalled model -> 422
        assert (
            await client.post(
                "/api/v1/eval/trials",
                headers=headers,
                json={"candidate_model": "not-installed:7b"},
            )
        ).status_code == 422
        # Runtime unavailable -> 503
        fail_runtime["down"] = True
        assert (
            await client.post(
                "/api/v1/eval/trials",
                headers=headers,
                json={"candidate_model": "qwen4:35b-a3b"},
            )
        ).status_code == 503
        fail_runtime["down"] = False

        # ME-15: Canonical same model + ctx rejected with explicit code same_model_and_ctx
        r_same = await client.post(
            "/api/v1/eval/trials",
            headers=headers,
            json={"candidate_model": "qwen3.5:35b-a3b-q8_0"},
        )
        assert r_same.status_code == 422
        assert r_same.json()["detail"]["code"] == "same_model_and_ctx"

        # Create active trial #1
        r_t1 = await client.post(
            "/api/v1/eval/trials",
            headers=headers,
            json={"candidate_model": "qwen4:35b-a3b", "name": "Trial One"},
        )
        assert r_t1.status_code == 201
        t1_id = r_t1.json()["id"]

        # Second active trial via API rejected with 409 trial_already_active!
        r_dup_active = await client.post(
            "/api/v1/eval/trials",
            headers=headers,
            json={"candidate_model": "qwen4:35b-a3b", "name": "Second Active"},
        )
        assert r_dup_active.status_code == 409
        assert r_dup_active.json()["detail"]["code"] == "trial_already_active"

        # GET /trials and 404s on missing trial IDs
        r_list = await client.get("/api/v1/eval/trials", headers=headers)
        assert r_list.status_code == 200 and len(r_list.json()["trials"]) == 1
        missing_id = uuid.uuid4()
        assert (
            await client.patch(
                f"/api/v1/eval/trials/{missing_id}", headers=headers, json={"status": "paused"}
            )
        ).status_code == 404
        assert (
            await client.get(f"/api/v1/eval/trials/{missing_id}/next", headers=headers)
        ).status_code == 404
        assert (
            await client.get(f"/api/v1/eval/trials/{missing_id}/report", headers=headers)
        ).status_code == 404

        # 2. Pause trial, update quota/threshold/notes, test 409 baseline_mismatch on resume,
        #    then revert active model and resume cleanly!
        r_pause = await client.patch(
            f"/api/v1/eval/trials/{t1_id}",
            headers=headers,
            json={
                "status": "paused",
                "daily_shadow_quota": 15,
                "queue_pause_threshold": 25,
                "notes": "Paused cleanly",
            },
        )
        assert r_pause.status_code == 200
        assert r_pause.json()["status"] == "paused"
        assert r_pause.json()["daily_shadow_quota"] == 15
        assert (
            await client.patch(
                f"/api/v1/eval/trials/{t1_id}",
                headers=headers,
                json={"notes": "x" * 501},
            )
        ).status_code == 422

        # Change active model in app_settings -> resume MUST fail with 409 baseline_mismatch!
        with bypass_sync_guard():
            async with session_factory() as s:
                app_row = await s.get(AppSettings, 1)
                assert app_row is not None
                app_row.llm_chat_model = "gemma4:26b"
                await s.commit()
        r_mismatch = await client.patch(
            f"/api/v1/eval/trials/{t1_id}", headers=headers, json={"status": "active"}
        )
        assert r_mismatch.status_code == 409
        assert r_mismatch.json()["detail"]["code"] == "baseline_mismatch"

        # Restore active model -> resume succeeds and clears pause_reason & consecutive_failures!
        with bypass_sync_guard():
            async with session_factory() as s:
                app_row = await s.get(AppSettings, 1)
                assert app_row is not None
                app_row.llm_chat_model = None
                tr_row = await s.get(ModelAbTrial, uuid.UUID(t1_id))
                assert tr_row is not None
                tr_row.consecutive_failures = 3
                await s.commit()
        r_resume = await client.patch(
            f"/api/v1/eval/trials/{t1_id}", headers=headers, json={"status": "active"}
        )
        assert r_resume.status_code == 200
        assert r_resume.json()["status"] == "active"
        assert r_resume.json()["consecutive_failures"] == 0
        assert r_resume.json()["pause_reason"] is None

        # 3. Seed 4 items: 2 with baseline_first, 2 with candidate_first to exercise BOTH blind
        #    order mappings, reveals, 'a'/'b'/'same'/'both_bad', better_tier_choice, duplicate 409!
        async with session_factory() as s:
            tr_obj = await s.get(ModelAbTrial, uuid.UUID(t1_id))
            assert tr_obj is not None
            salt = tr_obj.order_salt

        bf_id1 = _find_item_id_for_order(salt, "baseline_first")
        bf_id2 = _find_item_id_for_order(salt, "baseline_first")
        cf_id1 = _find_item_id_for_order(salt, "candidate_first")
        cf_id2 = _find_item_id_for_order(salt, "candidate_first")

        base_enr_by_item: dict[uuid.UUID, ItemEnrichment] = {}
        with bypass_sync_guard():
            async with session_factory() as s:
                feed = Feed(
                    id=uuid.uuid4(),
                    feed_url="https://ev03-orders.example/rss",
                    title="Orders Feed",
                    status="active",
                )
                s.add(feed)
                await s.flush()
                for idx, iid in enumerate([bf_id1, cf_id1, bf_id2, cf_id2], start=1):
                    now_i = datetime.now(UTC) - timedelta(minutes=idx)
                    item = Item(
                        id=iid,
                        feed_id=feed.id,
                        guid=f"ord-{idx}",
                        raw_url=f"https://ev03-orders.example/{idx}",
                        canonical_url=f"https://ev03-orders.example/{idx}",
                        title=f"Order Item {idx}",
                        fetched_at=now_i,
                        extraction_status="ok",
                        extracted_text="Systems article body text " * 20,
                        state="unread",
                        read_state_updated_at=now_i,
                        starred_updated_at=now_i,
                    )
                    s.add(item)
                    await s.flush()
                    base_e = ItemEnrichment(
                        id=uuid.uuid4(),
                        item_id=iid,
                        is_current=True,
                        status="completed",
                        model_name="qwen3.5:35b-a3b-q8_0",
                        num_ctx=8192,
                        tldr=f"Baseline TLDR {idx}",
                        takeaways=["Base 1", "Base 2"],
                        depth_type="deep-dive",
                        relevance_tier=3,
                        relevance_rationale="Base rationale",
                        created_at=now_i + timedelta(seconds=10),
                    )
                    s.add(base_e)
                    await s.flush()
                    base_enr_by_item[iid] = base_e
                    # Shadow row created 500s later to verify readiness_lag_ms ignores shadow (D10)
                    s.add(
                        ItemEnrichment(
                            id=uuid.uuid4(),
                            item_id=iid,
                            is_current=False,
                            status="completed",
                            model_name="qwen4:35b-a3b",
                            num_ctx=8192,
                            tldr=f"Candidate TLDR {idx}",
                            takeaways=["Cand 1", "Cand 2"],
                            depth_type="deep-dive",
                            relevance_tier=5 if idx != 3 else 3,
                            relevance_rationale="Cand rationale",
                            trial_id=uuid.UUID(t1_id),
                            baseline_enrichment_id=base_e.id,
                            created_at=now_i + timedelta(seconds=500),
                        )
                    )
                await s.commit()

        # 1l-T08 D10 checks BEFORE voting:
        # (a) /api/v1/sync/bootstrap never exposes shadow rows
        r_boot = await client.get("/api/v1/sync/bootstrap", headers=headers)
        assert r_boot.status_code == 200
        for boot_item in r_boot.json()["items"]:
            enr = boot_item.get("enrichment")
            if enr is not None:
                assert enr["model_name"] == "qwen3.5:35b-a3b-q8_0"
                assert "Candidate TLDR" not in (enr.get("tldr") or "")

        # (b) /api/v1/llm/re-enrich-estimate excludes shadow rows (0 eligible for active qwen3.5!)
        r_est = await client.get("/api/v1/llm/re-enrich-estimate", headers=headers)
        assert r_est.status_code == 200
        assert r_est.json()["eligible_count"] == 0

        # (c) readiness_lag in query_metrics_summary reflects enrich_item (+10s), NOT shadow (+500s)
        async with session_factory() as s:
            from smartrss.db.models import StageMetric

            s.add(
                StageMetric(
                    job_type="enrich_item",
                    status="ok",
                    queue_wait_ms=0,
                    duration_ms=1000,
                    readiness_lag_ms=10_000,
                )
            )
            s.add(
                StageMetric(
                    job_type="shadow_enrich_item",
                    status="ok",
                    queue_wait_ms=0,
                    duration_ms=1000,
                    readiness_lag_ms=500_000,
                )
            )
            await s.commit()
            msum = await query_metrics_summary(s, window="24h")
            lag_p50 = msum["readiness_lag"]["p50_ms"]
            assert msum["readiness_lag"]["count"] == 1
            assert lag_p50 == 10_000.0

        # Vote through all 4 pairs covering BOTH orders, 'a'/'b'/'same'/'both_bad',
        # better_tier_choice ('a', 'b', 'same'), bad notes 422, and duplicate vote 409!
        seen_orders: set[str] = set()
        vote_specs = [
            # (choice, better_tier_choice)
            ("a", "b"),
            ("b", "a"),
            ("same", "same"),
            ("both_bad", None),
        ]
        first_voted_payload: dict[str, Any] | None = None
        for idx, (choice, btc) in enumerate(vote_specs):
            r_next = await client.get(f"/api/v1/eval/trials/{t1_id}/next", headers=headers)
            assert r_next.status_code == 200
            pair_dto = r_next.json()["pair"]
            assert pair_dto is not None
            iid_str = pair_dto["item_id"]
            order = compute_blind_order(salt, uuid.UUID(iid_str))
            seen_orders.add(order)

            if idx == 0:
                # Overlong notes -> 422
                assert (
                    await client.post(
                        f"/api/v1/eval/trials/{t1_id}/votes",
                        headers=headers,
                        json={
                            "item_id": iid_str,
                            "pair_token": pair_dto["pair_token"],
                            "choice": "a",
                            "notes": "x" * 501,
                        },
                    )
                ).status_code == 422

            payload: dict[str, Any] = {
                "item_id": iid_str,
                "pair_token": pair_dto["pair_token"],
                "choice": choice,
                "notes": f"vote {idx}",
            }
            if btc is not None:
                payload["better_tier_choice"] = btc

            r_vote = await client.post(
                f"/api/v1/eval/trials/{t1_id}/votes", headers=headers, json=payload
            )
            assert r_vote.status_code == 200, r_vote.text
            vd = r_vote.json()
            assert vd["presented_order"] == order
            if order == "baseline_first":
                assert vd["panel_a_model"] == "qwen3.5:35b-a3b-q8_0"
                assert vd["panel_b_model"] == "qwen4:35b-a3b"
                if choice == "a":
                    assert vd["winner"] == "baseline"
                elif choice == "b":
                    assert vd["winner"] == "candidate"
            else:
                assert vd["panel_a_model"] == "qwen4:35b-a3b"
                assert vd["panel_b_model"] == "qwen3.5:35b-a3b-q8_0"
                if choice == "a":
                    assert vd["winner"] == "candidate"
                elif choice == "b":
                    assert vd["winner"] == "baseline"
            if choice == "same":
                assert vd["winner"] == "tie"
            elif choice == "both_bad":
                assert vd["winner"] == "both_bad"
            if first_voted_payload is None:
                first_voted_payload = payload

        assert seen_orders == {"baseline_first", "candidate_first"}

        # Duplicate vote on already-voted item -> 409 already_voted!
        assert first_voted_payload is not None
        r_dup_vote = await client.post(
            f"/api/v1/eval/trials/{t1_id}/votes", headers=headers, json=first_voted_payload
        )
        assert r_dup_vote.status_code == 409
        assert r_dup_vote.json()["detail"]["code"] == "already_voted"

        # EV-09: Re-enriching an ALREADY-VOTED item must NOT inflate stale_pairs_count!
        with bypass_sync_guard():
            async with session_factory() as s:
                old_b = await s.get(ItemEnrichment, base_enr_by_item[bf_id1].id)
                assert old_b is not None
                old_b.is_current = False
                await s.commit()

        r_rep = await client.get(f"/api/v1/eval/trials/{t1_id}/report", headers=headers)
        assert r_rep.status_code == 200
        rep_json = r_rep.json()
        assert rep_json["stale_pairs_count"] == 0
        assert rep_json["summary"]["total_votes"] == 4
        assert rep_json["summary"]["ties"] == 1
        assert rep_json["summary"]["both_bad"] == 1

        # Complete trial -> subsequent status change rejected with 409 trial_closed
        r_comp = await client.patch(
            f"/api/v1/eval/trials/{t1_id}", headers=headers, json={"status": "completed"}
        )
        assert r_comp.status_code == 200 and r_comp.json()["status"] == "completed"
        r_reopen = await client.patch(
            f"/api/v1/eval/trials/{t1_id}", headers=headers, json={"status": "active"}
        )
        assert r_reopen.status_code == 409
        assert r_reopen.json()["detail"]["code"] == "trial_closed"

    # 4. 1l-T07 (L2): SIGTERM / CancelledError mid-bakeoff returns partial report & unloads model
    with bypass_sync_guard():
        async with session_factory() as s:
            ds_sig = await export_bakeoff_dataset(s, max_num_ctx=16384)

    sig_unloads: list[str] = []
    call_count = 0

    async def sig_handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_count
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_payload())
        if req.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            if body.get("keep_alive") == 0:
                sig_unloads.append(body["model"])
                return httpx.Response(200, json={"done": True})
            call_count += 1
            if call_count == 2:
                raise asyncio.CancelledError()
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "done": True,
                    "message": {"role": "assistant", "content": _ollama_enrichment_json()},
                },
            )
        return httpx.Response(404)

    async with LLMAdapter(cfg, transport=httpx.MockTransport(sig_handler)) as sig_ad:
        sig_runner = BakeoffRunner(
            sig_ad, settings=cfg, engine=db_engine, session_factory=session_factory
        )
        sig_rep = await sig_runner.run(
            ds_sig,
            models=["qwen4:35b-a3b"],
            exclusive_lock=True,
            noise_floor=False,
        )
        assert sig_rep.completed is False
        assert sig_rep.abort_reason == "interrupted"
        assert len(sig_rep.runs["qwen4:35b-a3b"].results) == 1
        assert "qwen4:35b-a3b" in sig_unloads
