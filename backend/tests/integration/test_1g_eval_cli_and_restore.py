"""Real-PG integration tests for EvalRunner (1g-T12), CLI & restore-drill parity (1g-T13)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from smartrss.cli import app as cli_app
from smartrss.config import Settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    FeedbackEvent,
    InterestProfile,
    Item,
    ItemEnrichment,
    Job,
    PromptConfig,
    ResearchSource,
    SyncChange,
)
from smartrss.db.sync_log import (
    APP_SETTINGS_ENTITY_ID,
    INTEREST_PROFILE_ENTITY_ID,
    SyncEvent,
    sync_log,
)
from smartrss.domain.evaluation import (
    EvalCase,
    EvalDataset,
    EvalReport,
    EvalResearchSource,
    text_sha256,
)
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.llm.adapter import (
    EnrichmentCallResult,
    LLMCallMetrics,
    LLMContextLengthError,
    LLMContextTruncatedError,
)
from smartrss.llm.eval_runner import EvalRunner
from smartrss.llm.schema import EnrichmentOutput, NormalizedTag

pytestmark = pytest.mark.integration

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "eval" / "eval_corpus.json"
REPO_ROOT = Path(__file__).resolve().parents[3]


class _DeterministicEvalAdapter:
    """Recorded fake adapter returning high tiers for technical keywords and low tiers for fluff."""

    def __init__(self) -> None:
        self.effective_num_ctx = 8192
        self.prompts_seen: list[str] = []

    async def __aenter__(self) -> _DeterministicEvalAdapter:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def enrich(
        self,
        messages: list[dict[str, str]],
        *,
        model: str,
        num_ctx: int | None = None,
        thinking_mode: Any = None,
        estimated_prompt_tokens: int = 0,
        estimated_system_tokens: int = 0,
        include_research_context: bool = False,
    ) -> EnrichmentCallResult:
        user_text = messages[1]["content"]
        self.prompts_seen.append(user_text)
        # Inspect ONLY the article metadata/content section so calibration text doesn't affect fake
        # score
        meta_idx = user_text.find("## Article Metadata")
        article_part = user_text[meta_idx:] if meta_idx != -1 else user_text
        lower = article_part.lower()
        is_tech = any(
            kw in lower
            for kw in ("postgresql", "ring buffers", "flashattention", "bgp", "llama.cpp", "sqlite")
        )
        tier = 4 if is_tech else 1
        return EnrichmentCallResult(
            output=EnrichmentOutput(
                tldr="Deterministic summary.",
                takeaways=["Takeaway 1", "Takeaway 2"],
                tags=["tech" if is_tech else "fluff"],
                depth_type="deep-dive" if is_tech else "news-brief",
                relevance_tier=tier,
                relevance_rationale="Deterministic eval prediction.",
                research_context="Paper finding." if include_research_context else None,
            ),
            tags=[NormalizedTag(slug="tech", display_name="Tech")],
            metrics=LLMCallMetrics(
                model_name=model,
                prompt_eval_ms=5,
                generation_ms=10,
                total_latency_ms=15,
                prompt_tokens=estimated_prompt_tokens or 150,
                completion_tokens=40,
                parse_retries=0,
            ),
        )


async def test_1g_t12_eval_runner_zero_mutation_gd05_exclusion_and_gd06_lock_modes(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1g-T12: Zero DB mutation, GD-05 duplicate/cluster exclusion, GD-06 per-case & exclusive
    locks."""
    dataset = EvalDataset.model_validate_json(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert len(dataset.cases) == 14

    async with session_factory() as s:
        before_enr = await s.scalar(sa.select(sa.func.count()).select_from(ItemEnrichment))
        before_jobs = await s.scalar(sa.select(sa.func.count()).select_from(Job))
        before_sync = await s.scalar(sa.select(sa.func.count()).select_from(SyncChange))

    adapter = _DeterministicEvalAdapter()
    runner = EvalRunner(adapter, engine=db_engine)

    # 1. leave_one_out mode: duplicate/cluster peers MUST NOT appear in each other's calibration
    # examples (GD-05)
    rep_loo = await runner.run(
        dataset, calibration_mode="leave_one_out", calibration_max_examples=6
    )
    assert rep_loo.completed is True
    assert rep_loo.metrics.evaluated_cases == 14
    assert rep_loo.metrics.pairwise_concordance == pytest.approx(1.0)
    assert rep_loo.metrics.alignment_accuracy == pytest.approx(1.0)

    by_id = {str(p.item_id): p for p in rep_loo.predictions}
    # Pair 1: 0006 & 0007 share canonical_url & cluster_id
    id_6 = "10000000-0000-0000-0000-000000000006"
    id_7 = "10000000-0000-0000-0000-000000000007"
    assert id_7 not in by_id[id_6].calibration_example_item_ids
    assert id_6 not in by_id[id_7].calibration_example_item_ids
    # Pair 2: 0012 & 0013 share canonical_url & cluster_id
    id_12 = "10000000-0000-0000-0000-000000000012"
    id_13 = "10000000-0000-0000-0000-000000000013"
    assert id_13 not in by_id[id_12].calibration_example_item_ids
    assert id_12 not in by_id[id_13].calibration_example_item_ids
    # Adversarial item 0014 IS selected for other cases (GD-14 guarantee)
    adv_id = "10000000-0000-0000-0000-000000000014"
    assert any(adv_id in p.calibration_example_item_ids for p in rep_loo.predictions)

    # 2. temporal & off modes + feed instruction overrides
    rep_off = await runner.run(
        dataset,
        calibration_mode="off",
        feed_instructions_overrides={
            uuid.UUID("20000000-0000-0000-0000-000000000001"): "Override instruction text"
        },
    )
    assert all(p.calibration_examples_used == 0 for p in rep_off.predictions)
    rep_temp = await runner.run(dataset, calibration_mode="temporal")
    assert rep_temp.completed is True

    # 3. GD-06: Per-case lock contention -> timeout produces partial report (completed=False,
    # lock_timeout)
    async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as acquired:
        assert acquired is True
        partial = await runner.run(
            dataset,
            calibration_mode="off",
            lock_wait_seconds=0.1,
            lock_poll_interval=0.05,
        )
        assert partial.completed is False
        assert partial.abort_reason == "lock_timeout"
        assert len(partial.predictions) == 0

    # 4. GD-06: --exclusive holds LOCK_LLM_SLOT across full run and releases cleanly afterwards
    small_ds = dataset.model_copy(update={"cases": dataset.cases[:2]})
    rep_excl = await runner.run(
        small_ds,
        calibration_mode="off",
        exclusive_lock=True,
        lock_wait_seconds=2.0,
    )
    assert rep_excl.completed is True
    assert rep_excl.provenance.exclusive_lock is True
    # Lock MUST be released after exclusive run finishes
    async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as post_acq:
        assert post_acq is True

    # 5. Zero DB mutations guaranteed
    async with session_factory() as s:
        assert await s.scalar(sa.select(sa.func.count()).select_from(ItemEnrichment)) == before_enr
        assert await s.scalar(sa.select(sa.func.count()).select_from(Job)) == before_jobs
        assert await s.scalar(sa.select(sa.func.count()).select_from(SyncChange)) == before_sync


async def test_1g_t13_cli_eval_feedback_settings_research_and_restore_drill_parity(
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    tmp_path: Path,
) -> None:
    """1g-T13: CLI eval export/run/compare, feedback summary, settings, research default & restore-
    drill."""
    now = datetime.now(UTC)
    fid = uuid.uuid4()
    iid_up = uuid.uuid4()
    iid_down = uuid.uuid4()
    iid_cleared = uuid.uuid4()

    async with session_factory() as s:
        s.add(Feed(id=fid, feed_url="https://cli1g.example.org/rss", title="CLI Eval Feed"))
        for iid, title in (
            (iid_up, "PostgreSQL Internals"),
            (iid_down, "Gadget Deals Spam"),
            (iid_cleared, "Cleared Vote Item"),
        ):
            s.add(
                Item(
                    id=iid,
                    feed_id=fid,
                    guid=f"cli-{iid.hex[:8]}",
                    raw_url=f"https://cli1g.example.org/{iid.hex[:8]}",
                    canonical_url=f"https://cli1g.example.org/{iid.hex[:8]}",
                    title=title,
                    raw_summary="Summary text.",
                    extraction_status="ok",
                    state="unread",
                    fetched_at=now,
                    read_state_updated_at=now,
                    starred_updated_at=now,
                )
            )
        await s.flush()
        s.add(
            ResearchSource(
                id=uuid.uuid4(),
                item_id=iid_up,
                source_url="https://arxiv.org/pdf/2601.00001.pdf",
                canonical_source_url="https://arxiv.org/pdf/2601.00001.pdf",
                source_type="arxiv",
                title="PostgreSQL Storage Paper",
                trigger_reason="feed_policy",
                fetch_status="ok",
                hop_depth=1,
                extracted_excerpt="Benchmark shows 2.4x WAL throughput improvement.",
                content_fetched_at=now,
                fetched_at=now,
            )
        )
        s.add_all(
            [
                FeedbackEvent(
                    id=uuid.uuid4(),
                    target_type="item",
                    target_id=iid_up,
                    feedback_type="thumbs_up",
                    reason_text="Great depth",
                    payload={
                        "enrichment_id": str(uuid.uuid4()),
                        "prompt_config_id": "not-a-valid-uuid",
                        "relevance_tier": 4,
                        "had_research_context": True,
                    },
                    effective_ts=now,
                    created_at=now,
                ),
                FeedbackEvent(
                    id=uuid.uuid4(),
                    target_type="item",
                    target_id=iid_down,
                    feedback_type="thumbs_down",
                    reason_text="Spam",
                    effective_ts=now,
                    created_at=now,
                ),
                FeedbackEvent(
                    id=uuid.uuid4(),
                    target_type="item",
                    target_id=iid_cleared,
                    feedback_type="thumbs_up",
                    effective_ts=now,
                    created_at=now,
                ),
                FeedbackEvent(
                    id=uuid.uuid4(),
                    target_type="item",
                    target_id=iid_cleared,
                    feedback_type="clear_vote",
                    effective_ts=now,
                    created_at=now,
                    client_seq=2,
                ),
            ]
        )
        await s.flush()
        await sync_log.record(
            s,
            [
                SyncEvent("feed", fid, "upsert"),
                SyncEvent("item", iid_up, "upsert"),
                SyncEvent("item", iid_down, "upsert"),
                SyncEvent("item", iid_cleared, "upsert"),
            ],
        )
        await s.commit()

    runner = CliRunner()
    mock_settings = Settings(database_url=test_db_url)
    ds_path = tmp_path / "exported.json"
    rep1_path = tmp_path / "base.json"
    rep2_path = tmp_path / "cand.json"

    with (
        patch("smartrss.cli.get_settings", return_value=mock_settings),
        patch("smartrss.cli.LLMAdapter", return_value=_DeterministicEvalAdapter()),
    ):
        # 1. feedback summary
        res_sum = await asyncio.to_thread(runner.invoke, cli_app, ["feedback", "summary", "--json"])
        assert res_sum.exit_code == 0, res_sum.output
        sum_data = json.loads(res_sum.output)
        assert sum_data["labeled_items_total"] == 2
        assert sum_data["thumbs_up_items"] == 1
        assert sum_data["thumbs_down_items"] == 1

        # 2. eval export (excludes cleared item!)
        res_exp = await asyncio.to_thread(
            runner.invoke, cli_app, ["eval", "export", "--out", str(ds_path)]
        )
        assert res_exp.exit_code == 0, res_exp.output
        exported = EvalDataset.model_validate_json(ds_path.read_text(encoding="utf-8"))
        assert len(exported.cases) == 2

        # 3. eval run (off vs leave_one_out) -> eval compare
        res_r1 = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            [
                "eval",
                "run",
                "--dataset",
                str(ds_path),
                "--calibration-mode",
                "off",
                "--out",
                str(rep1_path),
            ],
        )
        assert res_r1.exit_code == 0, res_r1.output
        assert EvalReport.model_validate_json(rep1_path.read_text(encoding="utf-8")).completed

        res_r2 = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            [
                "eval",
                "run",
                "--dataset",
                str(ds_path),
                "--calibration-mode",
                "leave_one_out",
                "--out",
                str(rep2_path),
            ],
        )
        assert res_r2.exit_code == 0, res_r2.output

        res_cmp = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            ["eval", "compare", str(rep1_path), str(rep2_path), "--json"],
        )
        assert res_cmp.exit_code == 0, res_cmp.output
        cmp_data = json.loads(res_cmp.output)
        assert cmp_data["shared_cases"] == 2

        # 4. settings set calibration_max_examples 4
        res_set = await asyncio.to_thread(
            runner.invoke, cli_app, ["settings", "set", "calibration_max_examples", "4"]
        )
        assert res_set.exit_code == 0, res_set.output
        async with session_factory() as s:
            st = await s.get(AppSettings, 1)
            assert st is not None
            assert st.calibration_max_examples == 4

        # 5. research run defaults to --include-pdfs (TR-04 Option B)
        res_rr = await asyncio.to_thread(
            runner.invoke, cli_app, ["research", "run", str(iid_up), "--json"]
        )
        assert res_rr.exit_code == 0, res_rr.output
        assert json.loads(res_rr.output)["include_pdfs"] is True

    # 6. restore-drill.sh DRILL_TABLES parity covering feedback_events (T9)
    drill_script = (REPO_ROOT / "scripts" / "restore-drill.sh").read_text(encoding="utf-8")
    assert "feedback_events" in drill_script
    # Run bash syntax check + verify feedback_events is inside DRILL_TABLES array
    syntax = await asyncio.to_thread(
        subprocess.run,
        ["bash", "-n", str(REPO_ROOT / "scripts" / "restore-drill.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr
    drill_path = REPO_ROOT / "scripts" / "restore-drill.sh"
    extract = await asyncio.to_thread(
        subprocess.run,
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
    drill_tables = set(extract.stdout.strip().splitlines())
    assert "feedback_events" in drill_tables
    assert "research_sources" in drill_tables
    assert "item_enrichments" in drill_tables


async def test_l03_eval_runner_overflow_ladder_and_error_prediction() -> None:
    """L-03: Exercises every rung of EvalRunner's Y-10 overflow recovery ladder plus
    per-case error prediction capture without crashing the run."""
    now = datetime.now(UTC)
    long_article = "Detailed PostgreSQL MVCC vacuum internals analysis. " * 220
    long_research = "Primary research benchmark showing 3.1x throughput speedup. " * 120

    def _make_case(idx: int) -> EvalCase:
        return EvalCase(
            item_id=uuid.uuid4(),
            feed_id=uuid.uuid4(),
            feed_title="Systems Blog",
            title=f"Overflow Test Case {idx}",
            raw_url=f"https://overflow.example.org/{idx}",
            canonical_url=f"https://overflow.example.org/{idx}",
            extracted_text=long_article,
            raw_summary="Short plain summary fallback text.",
            extraction_status="ok",
            research_sources=[
                EvalResearchSource(
                    source_url=f"https://arxiv.org/pdf/2601.0000{idx}.pdf",
                    source_type="arxiv",
                    title="Research Paper",
                    page_count=12,
                    excerpt=long_research,
                )
            ],
            label="thumbs_up",
            feedback_effective_ts=now,
        )

    class _LadderAdapter:
        """Fails the first `fail_count` attempts with overflow errors, then succeeds."""

        def __init__(self, fail_sequence: list[Exception]) -> None:
            self.effective_num_ctx = 8192
            self._fails = list(fail_sequence)
            self.attempts = 0
            self.seen_include_research: list[bool] = []

        async def enrich(
            self,
            messages: list[dict[str, str]],
            *,
            model: str,
            estimated_prompt_tokens: int = 0,
            estimated_system_tokens: int = 0,
            include_research_context: bool = False,
            **_kwargs: Any,
        ) -> EnrichmentCallResult:
            self.attempts += 1
            self.seen_include_research.append(include_research_context)
            if self._fails:
                raise self._fails.pop(0)
            return EnrichmentCallResult(
                output=EnrichmentOutput(
                    tldr="Recovered summary.",
                    takeaways=["Point 1", "Point 2"],
                    tags=["systems"],
                    depth_type="deep-dive",
                    relevance_tier=4,
                    relevance_rationale="Recovered via overflow ladder.",
                    research_context="Paper insight." if include_research_context else None,
                ),
                tags=[NormalizedTag(slug="systems", display_name="Systems")],
                metrics=LLMCallMetrics(
                    model_name=model,
                    prompt_eval_ms=4,
                    generation_ms=8,
                    total_latency_ms=12,
                    prompt_tokens=estimated_prompt_tokens or 100,
                    completion_tokens=30,
                    parse_retries=0,
                ),
            )

    ov1 = LLMContextLengthError(
        "context length exceeded",
        actual_prompt_tokens=8600,
        context_limit_tokens=8192,
    )
    ov2 = LLMContextTruncatedError(
        "prompt silently truncated",
        actual_prompt_tokens=8400,
        context_limit_tokens=8192,
    )

    # Rung 1: shrunk retry succeeds (attempt 2, with research)
    ad1 = _LadderAdapter([ov1])
    rep1 = await EvalRunner(ad1, engine=None).run(  # type: ignore[arg-type]
        EvalDataset(source="fixture", exported_at=now, cases=[_make_case(1)]),
        calibration_mode="off",
    )
    assert rep1.completed is True
    assert rep1.predictions[0].predicted_tier == 4
    assert rep1.predictions[0].error is None
    assert ad1.attempts == 2

    # Rung 2: research-free retry succeeds (attempt 3, include_research_context=False)
    ad2 = _LadderAdapter([ov1, ov2])
    rep2 = await EvalRunner(ad2, engine=None).run(  # type: ignore[arg-type]
        EvalDataset(source="fixture", exported_at=now, cases=[_make_case(2)]),
        calibration_mode="off",
    )
    assert rep2.predictions[0].predicted_tier == 4
    assert ad2.attempts == 3
    assert ad2.seen_include_research[-1] is False

    # Rung 3: summary-only fallback succeeds (attempt 4)
    ad3 = _LadderAdapter([ov1, ov2, ov1])
    rep3 = await EvalRunner(ad3, engine=None).run(  # type: ignore[arg-type]
        EvalDataset(source="fixture", exported_at=now, cases=[_make_case(3)]),
        calibration_mode="off",
    )
    assert rep3.predictions[0].predicted_tier == 4
    assert ad3.attempts == 4

    # Rung 4: metadata-only fallback succeeds (attempt 5)
    ad4 = _LadderAdapter([ov1, ov2, ov1, ov2])
    rep4 = await EvalRunner(ad4, engine=None).run(  # type: ignore[arg-type]
        EvalDataset(source="fixture", exported_at=now, cases=[_make_case(4)]),
        calibration_mode="off",
    )
    assert rep4.predictions[0].predicted_tier == 4
    assert ad4.attempts == 5

    # Per-case generic/terminal failure -> captured in EvalCasePrediction.error
    ad_err = _LadderAdapter([RuntimeError("boom from adapter")])
    rep_err = await EvalRunner(ad_err, engine=None).run(  # type: ignore[arg-type]
        EvalDataset(source="fixture", exported_at=now, cases=[_make_case(5)]),
        calibration_mode="off",
    )
    assert rep_err.completed is True
    assert rep_err.metrics.failed_cases == 1
    assert rep_err.predictions[0].predicted_tier is None
    assert rep_err.predictions[0].error and "RuntimeError: boom" in rep_err.predictions[0].error


async def test_l03_eval_runner_gd06_exclusive_hold_aborts_and_cli_exit_codes(
    db_engine: AsyncEngine,
    test_db_url: str,
    tmp_path: Path,
) -> None:
    """L-03: Verifies --exclusive holds LOCK_LLM_SLOT during execution (from a 2nd PG conn),
    all GD-06 partial abort paths after >=1 case, and CLI exit codes 75 & 130."""
    dataset = EvalDataset.model_validate_json(FIXTURE_PATH.read_text(encoding="utf-8"))
    small_ds = dataset.model_copy(update={"cases": dataset.cases[:4]})

    # 1. Prove --exclusive ACTUALLY holds LOCK_LLM_SLOT on a 2nd PG connection mid-run
    entered_case1 = asyncio.Event()
    release_case1 = asyncio.Event()

    class _PausingAdapter(_DeterministicEvalAdapter):
        async def enrich(self, messages, **kwargs):  # type: ignore[no-untyped-def]
            if not entered_case1.is_set():
                entered_case1.set()
                await release_case1.wait()
            return await super().enrich(messages, **kwargs)

    runner_excl = EvalRunner(_PausingAdapter(), engine=db_engine)  # type: ignore[arg-type]
    task_excl = asyncio.create_task(
        runner_excl.run(small_ds, calibration_mode="off", exclusive_lock=True)
    )
    await entered_case1.wait()
    async with db_engine.connect() as conn2:
        got_lock = bool(
            (await conn2.execute(sa.text(f"SELECT pg_try_advisory_lock({LOCK_LLM_SLOT})"))).scalar()
        )
        assert got_lock is False, "LOCK_LLM_SLOT must be held during --exclusive run"
    release_case1.set()
    rep_excl = await task_excl
    assert rep_excl.completed is True
    assert len(rep_excl.predictions) == 4
    async with db_engine.connect() as conn3:
        got_after = bool(
            (await conn3.execute(sa.text(f"SELECT pg_try_advisory_lock({LOCK_LLM_SLOT})"))).scalar()
        )
        assert got_after is True
        await conn3.execute(sa.text(f"SELECT pg_advisory_unlock({LOCK_LLM_SLOT})"))

    # 2. --exclusive lock_timeout when slot is already held
    async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as acquired:
        assert acquired is True
        rep_excl_to = await EvalRunner(
            _DeterministicEvalAdapter(),  # type: ignore[arg-type]
            engine=db_engine,
        ).run(
            small_ds,
            calibration_mode="off",
            exclusive_lock=True,
            lock_wait_seconds=0.05,
            lock_poll_interval=0.02,
        )
    assert rep_excl_to.completed is False
    assert rep_excl_to.abort_reason == "lock_timeout"
    assert len(rep_excl_to.predictions) == 0

    # 3. --exclusive max_duration abort after 1 completed case
    fake_clock = [0.0]

    def _advancing_clock() -> float:
        return fake_clock[0]

    class _ClockBumpingAdapter(_DeterministicEvalAdapter):
        async def enrich(self, messages, **kwargs):  # type: ignore[no-untyped-def]
            fake_clock[0] += 10.0
            return await super().enrich(messages, **kwargs)

    rep_excl_dur = await EvalRunner(
        _ClockBumpingAdapter(),  # type: ignore[arg-type]
        engine=db_engine,
        clock=_advancing_clock,
    ).run(
        small_ds,
        calibration_mode="off",
        exclusive_lock=True,
        max_duration_seconds=5.0,
    )
    assert rep_excl_dur.completed is False
    assert rep_excl_dur.abort_reason == "max_duration"
    assert len(rep_excl_dur.predictions) == 1
    assert rep_excl_dur.metrics.evaluated_cases == 1

    # 4. Per-case max_duration abort after 1 completed case (before next case)
    fake_clock[0] = 0.0
    rep_pc_dur = await EvalRunner(
        _ClockBumpingAdapter(),  # type: ignore[arg-type]
        engine=db_engine,
        clock=_advancing_clock,
    ).run(
        small_ds,
        calibration_mode="off",
        exclusive_lock=False,
        max_duration_seconds=5.0,
    )
    assert rep_pc_dur.completed is False
    assert rep_pc_dur.abort_reason == "max_duration"
    assert len(rep_pc_dur.predictions) == 1

    # 5. Per-case max_duration abort while waiting on a contested LOCK_LLM_SLOT
    async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as acquired:
        assert acquired is True
        rep_wait_dur = await EvalRunner(
            _DeterministicEvalAdapter(),  # type: ignore[arg-type]
            engine=db_engine,
        ).run(
            small_ds,
            calibration_mode="off",
            exclusive_lock=False,
            lock_wait_seconds=5.0,
            lock_poll_interval=0.02,
            max_duration_seconds=0.06,
        )
    assert rep_wait_dur.completed is False
    assert rep_wait_dur.abort_reason == "max_duration"

    # 6. Mid-run CancelledError ("interrupted") after 1 completed case
    case_idx = [0]

    class _CancelOnSecondAdapter(_DeterministicEvalAdapter):
        async def enrich(self, messages, **kwargs):  # type: ignore[no-untyped-def]
            case_idx[0] += 1
            if case_idx[0] == 2:
                raise asyncio.CancelledError()
            return await super().enrich(messages, **kwargs)

    rep_int = await EvalRunner(
        _CancelOnSecondAdapter(),  # type: ignore[arg-type]
        engine=None,
    ).run(small_ds, calibration_mode="off")
    assert rep_int.completed is False
    assert rep_int.abort_reason == "interrupted"
    assert len(rep_int.predictions) == 1

    # 7. CLI exit code 75 (EX_TEMPFAIL) on lock_timeout and 130 on interrupted
    ds_file = tmp_path / "small.json"
    ds_file.write_text(small_ds.model_dump_json(), encoding="utf-8")
    out_75 = tmp_path / "out75.json"
    out_130 = tmp_path / "out130.json"
    cli_runner = CliRunner()
    mock_settings = Settings(database_url=test_db_url)

    async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as acquired:
        assert acquired is True
        with (
            patch("smartrss.cli.get_settings", return_value=mock_settings),
            patch("smartrss.cli.LLMAdapter", return_value=_DeterministicEvalAdapter()),
        ):
            res_75 = await asyncio.to_thread(
                cli_runner.invoke,
                cli_app,
                [
                    "eval",
                    "run",
                    "--dataset",
                    str(ds_file),
                    "--lock-wait-seconds",
                    "1",
                    "--out",
                    str(out_75),
                ],
            )
    assert res_75.exit_code == 75
    assert EvalReport.model_validate_json(out_75.read_text(encoding="utf-8")).abort_reason == (
        "lock_timeout"
    )

    case_idx[0] = 0
    with (
        patch("smartrss.cli.get_settings", return_value=mock_settings),
        patch("smartrss.cli.LLMAdapter", return_value=_CancelOnSecondAdapter()),
    ):
        res_130 = await asyncio.to_thread(
            cli_runner.invoke,
            cli_app,
            [
                "eval",
                "run",
                "--dataset",
                str(ds_file),
                "--no-lock",
                "--out",
                str(out_130),
            ],
        )
    assert res_130.exit_code == 130
    rep_130 = EvalReport.model_validate_json(out_130.read_text(encoding="utf-8"))
    assert rep_130.completed is False
    assert rep_130.abort_reason == "interrupted"
    assert len(rep_130.predictions) == 1


async def test_l04_eval_run_sigterm_writes_partial_report_and_exits_130(
    db_engine: AsyncEngine,
    test_db_url: str,
    tmp_path: Path,
) -> None:
    """L-04 / L-04-F1: Sending SIGTERM to a real `smartrss eval run` subprocess cancels cleanly,
    writes a valid partial EvalReport (completed=False, abort_reason='interrupted'),
    and exits with code 130. Requests `db_engine` directly so it runs standalone."""
    _ = db_engine
    dataset = EvalDataset.model_validate_json(FIXTURE_PATH.read_text(encoding="utf-8"))
    small_ds = dataset.model_copy(update={"cases": dataset.cases[:4]})
    ds_file = tmp_path / "sigterm_ds.json"
    out_file = tmp_path / "sigterm_out.json"
    marker_file = tmp_path / "case1_done.marker"
    ds_file.write_text(small_ds.model_dump_json(), encoding="utf-8")

    # Small runner script patching LLMAdapter with an async fake that writes a marker after case 1
    # and sleeps on case 2 so the parent can deliver SIGTERM deterministically.
    script_file = tmp_path / "run_eval_sigterm.py"
    script_file.write_text(
        f"""
import asyncio, sys
from pathlib import Path
from typing import Any
from unittest.mock import patch
from smartrss.cli import app
from smartrss.llm.adapter import EnrichmentCallResult, LLMCallMetrics
from smartrss.llm.schema import EnrichmentOutput, NormalizedTag

class _SlowFakeAdapter:
    effective_num_ctx = 8192
    def __init__(self, _cfg):
        self._n = 0
    async def __aenter__(self):
        return self
    async def __aexit__(self, *_exc):
        return None
    async def enrich(self, messages, *, model, **kwargs):
        self._n += 1
        if self._n >= 2:
            Path({str(marker_file)!r}).write_text("ready", encoding="utf-8")
            await asyncio.sleep(30.0)
        return EnrichmentCallResult(
            output=EnrichmentOutput(
                tldr="Done.", takeaways=["A"], tags=["t"], depth_type="deep-dive",
                relevance_tier=4, relevance_rationale="Ok.", research_context=None,
            ),
            tags=[NormalizedTag(slug="t", display_name="T")],
            metrics=LLMCallMetrics(
                model_name=model, prompt_eval_ms=1, generation_ms=1,
                total_latency_ms=2, prompt_tokens=50, completion_tokens=10, parse_retries=0,
            ),
        )

with patch("smartrss.cli.LLMAdapter", _SlowFakeAdapter):
    app(
        ["eval", "run", "--dataset", {str(ds_file)!r}, "--no-lock", "--out", {str(out_file)!r}],
        standalone_mode=True,
    )
""",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["DATABASE_URL"] = test_db_url
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script_file),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        # Wait until case 1 has completed and case 2 is sleeping
        for _ in range(100):
            if marker_file.exists():
                break
            await asyncio.sleep(0.05)
        assert marker_file.exists(), "Subprocess did not reach case 2 in time"

        proc.send_signal(signal.SIGTERM)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()

    assert proc.returncode == 130, f"stdout={stdout.decode()} stderr={stderr.decode()}"
    assert out_file.exists()
    rep = EvalReport.model_validate_json(out_file.read_text(encoding="utf-8"))
    assert rep.completed is False
    assert rep.abort_reason == "interrupted"
    assert len(rep.predictions) == 1


async def test_l06_eval_run_no_lock_loads_db_active_prompts_and_profile_and_fails_on_db_error(
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    tmp_path: Path,
) -> None:
    """L-06: `eval run --no-lock` still loads active DB prompts, model override & interest
    profile unless explicitly overridden, and fails loudly (exit 78) on DB errors."""
    custom_profile_md = "# Custom Active Profile\n- Prefer Rust & PostgreSQL internals."
    custom_sys = "Custom system prompt rubric for L-06.\nRespond with JSON matching the schema."
    custom_usr = (
        "Custom user prompt:\n{{feed_instructions}}\n{{interest_profile}}\n"
        "{{calibration_examples}}\n{{article_metadata}}\n{{article_content}}\n"
        "{{research_sources}}"
    )
    sys_id = uuid.uuid4()
    usr_id = uuid.uuid4()

    async with session_factory() as s:
        # Activate custom InterestProfile (version 2)
        existing_ips = (await s.execute(sa.select(InterestProfile))).scalars().all()
        for ip in existing_ips:
            ip.is_active = False
        await s.flush()
        s.add(
            InterestProfile(
                id=uuid.uuid4(),
                version=2,
                profile_markdown=custom_profile_md,
                is_active=True,
            )
        )
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("interest_profile", INTEREST_PROFILE_ENTITY_ID, "upsert")]
        )
        # Activate custom system & user prompts
        max_sys = int(
            (
                await s.scalar(
                    sa.select(sa.func.coalesce(sa.func.max(PromptConfig.version), 0)).where(
                        PromptConfig.name == "enrichment_system"
                    )
                )
            )
            or 0
        )
        max_usr = int(
            (
                await s.scalar(
                    sa.select(sa.func.coalesce(sa.func.max(PromptConfig.version), 0)).where(
                        PromptConfig.name == "enrichment_user"
                    )
                )
            )
            or 0
        )
        await s.execute(
            sa.update(PromptConfig)
            .where(PromptConfig.name.in_(("enrichment_system", "enrichment_user")))
            .values(is_active=False)
        )
        s.add_all(
            [
                PromptConfig(
                    id=sys_id,
                    name="enrichment_system",
                    version=max_sys + 1,
                    origin="user",
                    template_text=custom_sys,
                    model_override=None,
                    is_active=True,
                ),
                PromptConfig(
                    id=usr_id,
                    name="enrichment_user",
                    version=max_usr + 1,
                    origin="user",
                    template_text=custom_usr,
                    is_active=True,
                ),
            ]
        )
        app_row = await s.get(AppSettings, 1)
        assert app_row is not None
        app_row.llm_chat_model = "custom-override-model"
        await sync_log.record(s, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")])
        await s.commit()

    dataset = EvalDataset.model_validate_json(FIXTURE_PATH.read_text(encoding="utf-8"))
    one_case_ds = dataset.model_copy(update={"cases": dataset.cases[:1]})
    ds_file = tmp_path / "l06_ds.json"
    out_file = tmp_path / "l06_out.json"
    ds_file.write_text(one_case_ds.model_dump_json(), encoding="utf-8")

    cli_runner = CliRunner()
    mock_settings = Settings(database_url=test_db_url)
    with (
        patch("smartrss.cli.get_settings", return_value=mock_settings),
        patch("smartrss.cli.LLMAdapter", return_value=_DeterministicEvalAdapter()),
    ):
        res_ok = await asyncio.to_thread(
            cli_runner.invoke,
            cli_app,
            [
                "eval",
                "run",
                "--dataset",
                str(ds_file),
                "--no-lock",
                "--calibration-mode",
                "off",
                "--out",
                str(out_file),
            ],
        )
    assert res_ok.exit_code == 0, res_ok.output
    rep = EvalReport.model_validate_json(out_file.read_text(encoding="utf-8"))
    assert rep.provenance.system_prompt_id == sys_id
    assert rep.provenance.user_prompt_id == usr_id
    assert rep.provenance.system_prompt_sha256 == text_sha256(custom_sys)
    assert rep.provenance.user_prompt_sha256 == text_sha256(custom_usr)
    assert rep.provenance.interest_profile_version == 2
    assert rep.provenance.interest_profile_sha256 == text_sha256(custom_profile_md)
    assert rep.provenance.model_name == "custom-override-model"

    # Broken DATABASE_URL without explicit overrides -> fails loudly (EX_CONFIG=78), never silent!
    bad_settings = Settings(database_url="postgresql+psycopg://bad:bad@127.0.0.1:1/nonexistent")
    with (
        patch("smartrss.cli.get_settings", return_value=bad_settings),
        patch("smartrss.cli.LLMAdapter", return_value=_DeterministicEvalAdapter()),
    ):
        res_fail = await asyncio.to_thread(
            cli_runner.invoke,
            cli_app,
            [
                "eval",
                "run",
                "--dataset",
                str(ds_file),
                "--no-lock",
                "--calibration-mode",
                "off",
            ],
        )
    assert res_fail.exit_code == 78
    assert "ERROR:" in res_fail.output
    assert "DB config/dataset" in res_fail.output

    # L-06-F1: Non-DB setup error (e.g. LLMAdapter unreachable) must NOT be mislabeled as a DB
    # config/dataset error or mapped to EX_CONFIG (78).
    class _FailingAdapter:
        async def __aenter__(self) -> _FailingAdapter:
            raise RuntimeError("Ollama unreachable on 11434")

        async def __aexit__(self, *_exc: object) -> None:
            return None

    with (
        patch("smartrss.cli.get_settings", return_value=mock_settings),
        patch("smartrss.cli.LLMAdapter", return_value=_FailingAdapter()),
    ):
        res_llm_err = await asyncio.to_thread(
            cli_runner.invoke,
            cli_app,
            [
                "eval",
                "run",
                "--dataset",
                str(ds_file),
                "--no-lock",
                "--calibration-mode",
                "off",
            ],
        )
    assert res_llm_err.exit_code != 78, (
        f"Non-DB error must not be mapped to EX_CONFIG (78): {res_llm_err.output}"
    )
    assert "DB config" not in res_llm_err.output
    assert isinstance(res_llm_err.exception, RuntimeError)
    assert "Ollama unreachable" in str(res_llm_err.exception)
