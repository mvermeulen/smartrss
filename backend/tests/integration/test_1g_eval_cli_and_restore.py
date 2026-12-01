"""Real-PG integration tests for EvalRunner (1g-T12), CLI & restore-drill parity (1g-T13)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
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
    Item,
    ItemEnrichment,
    Job,
    ResearchSource,
    SyncChange,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.domain.evaluation import EvalDataset, EvalReport
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.llm.adapter import EnrichmentCallResult, LLMCallMetrics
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
