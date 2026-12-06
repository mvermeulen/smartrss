"""Milestone 1i PG16 coverage tests for llm_slot, enrich_item, ground_digest_transcript & eval."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss.audio.transcriber import (
    TranscriberAdapter,
    TranscriberAuthError,
    TranscriberConfigError,
    TranscriberItemTimeoutError,
    TranscriberUnavailableError,
    TranscriberUnconfiguredError,
)
from smartrss.config import Settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    Item,
    ItemEnrichment,
    ItemTranscript,
    Job,
)
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.domain.evaluation import DigestEvalCase, DigestEvalDataset
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.jobs.queue import claim_next_job, enqueue_job
from smartrss.llm.adapter import (
    DigestBatchCallResult,
    DigestEntryResearchCallResult,
    EnrichmentCallResult,
    EnrichmentParseError,
    LLMAdapter,
    LLMAuthError,
    LLMCallMetrics,
    LLMConfigOverflowError,
    LLMModelNotFoundError,
    LLMUnavailableError,
    LLMUnconfiguredError,
)
from smartrss.llm.eval_runner import EvalRunner, export_digest_eval_dataset
from smartrss.llm.schema import (
    DigestEntryBatchOutput,
    DigestEntryResearchOutput,
    DigestEntryScoreItem,
    EnrichmentOutput,
    NormalizedTag,
)
from smartrss.worker.llm_slot import (
    LLMCircuitBreaker,
    execute_ground_digest_transcript_with_breaker,
    execute_transcribe_audio_with_breaker,
    run_llm_daemon_loop,
    run_llm_once_slot,
)
from smartrss.worker.stages import enrich_digest_entry as ede_mod
from smartrss.worker.stages import enrich_item as ei_mod
from smartrss.worker.stages import transcribe_audio as ta_mod


def _fake_metrics(model: str = "qwen-test") -> LLMCallMetrics:
    return LLMCallMetrics(
        model_name=model,
        prompt_eval_ms=60,
        generation_ms=40,
        total_latency_ms=100,
        prompt_tokens=120,
        completion_tokens=40,
        tokens_per_sec=10.0,
    )


class _StubDigestLLM(LLMAdapter):
    """Deterministic LLMAdapter stub supporting enrich_item + digest batch scoring + errors."""

    def __init__(
        self,
        *,
        fail_exc: Exception | None = None,
        fail_batch_size_ge: int | None = None,
        transcript_tier: int = 5,
        headline_tier: int = 3,
    ) -> None:
        super().__init__(
            Settings(
                LLM_BASE_URL="http://127.0.0.1:11434",
                LLM_CHAT_MODEL="qwen-test",
                LLM_EMBED_MODEL="",
            )
        )
        self.fail_exc = fail_exc
        self.fail_batch_size_ge = fail_batch_size_ge
        self.transcript_tier = transcript_tier
        self.headline_tier = headline_tier
        self.digest_calls = 0

    @property
    def configured(self) -> bool:
        return True

    async def enrich(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        max_parse_retries: int = 2,
        include_research_context: bool = False,
        estimated_prompt_tokens: int | None = None,
        estimated_system_tokens: int | None = None,
        **_kwargs: Any,
    ) -> EnrichmentCallResult:
        if self.fail_exc is not None:
            raise self.fail_exc
        return EnrichmentCallResult(
            output=EnrichmentOutput(
                tldr="Podcast episode covering kernel isolation.",
                takeaways=["Seccomp blocks TCP", "Audio runs locally"],
                tags=["linux", "security"],
                depth_type="discussion",
                relevance_tier=4,
                relevance_rationale="Aligned with systems security.",
            ),
            tags=[
                NormalizedTag(slug="linux", display_name="Linux"),
                NormalizedTag(slug="security", display_name="Security"),
            ],
            metrics=_fake_metrics(model or "qwen-test"),
        )

    async def score_digest_entries(
        self,
        messages: list[dict[str, str]],
        *,
        expected_ids: Any,
        model: str | None = None,
        max_parse_retries: int = 2,
        estimated_prompt_tokens: int | None = None,
        estimated_system_tokens: int | None = None,
        **_kwargs: Any,
    ) -> DigestBatchCallResult:
        self.digest_calls += 1
        if self.fail_exc is not None:
            raise self.fail_exc
        exp_list = list(expected_ids)
        if self.fail_batch_size_ge is not None and len(exp_list) >= self.fail_batch_size_ge:
            raise EnrichmentParseError(
                "Simulated batch parse failure triggering split",
                parse_retries=1,
                metrics=_fake_metrics(),
            )
        user_msg = "\n".join(m.get("content", "") for m in messages)
        is_transcript_call = "source=transcript" in user_msg
        tier = self.transcript_tier if is_transcript_call else self.headline_tier
        entries = [
            DigestEntryScoreItem(
                id=eid,
                gist=(
                    f"Transcript-grounded gist for {eid}"
                    if is_transcript_call
                    else f"Headline gist for {eid}"
                ),
                tier=tier,
                why=("Updated from transcript" if is_transcript_call else "Scored from headline"),
            )
            for eid in exp_list
        ]
        return DigestBatchCallResult(
            output=DigestEntryBatchOutput(entries=entries),
            metrics=_fake_metrics(model or "qwen-test"),
        )

    async def synthesize_digest_entry_research(
        self,
        messages: list[dict[str, str]],
        *,
        require_grounded_gist: bool = False,
        model: str | None = None,
        estimated_prompt_tokens: int | None = None,
        estimated_system_tokens: int | None = None,
        **_kwargs: Any,
    ) -> DigestEntryResearchCallResult:
        if self.fail_exc is not None:
            raise self.fail_exc
        return DigestEntryResearchCallResult(
            output=DigestEntryResearchOutput(
                research_context="Transcript confirms seccomp BPF blocks TCP and io_uring.",
                grounded_gist="Seccomp BPF blocks TCP and io_uring inside ffmpeg subprocesses.",
            ),
            metrics=_fake_metrics(model or "qwen-test"),
        )


@dataclass
class _DummyCounters:
    items_enriched: int = 0
    jobs_failed: int = 0
    total_llm_ms: int = 0
    audio_transcribed: int = 0
    total_audio_gpu_ms: int = 0


async def _seed_podcast_with_transcript(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    content_kind: str = "podcast",
    with_enrichment: bool = True,
    with_transcript: bool = True,
    digest_entries: list[dict[str, Any]] | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    now = datetime.now(UTC)
    async with session_factory() as session:
        feed = Feed(
            id=uuid.uuid4(),
            feed_url=f"https://pod-{uuid.uuid4().hex[:8]}.example.net/rss.xml",
            site_url="https://pod.example.net",
            title="Systems Podcast",
            status="active",
            health_state="healthy",
            content_kind=content_kind,
            audio_policy={"mode": "on_demand", "language": None, "keep_audio_days": None},
        )
        session.add(feed)
        await session.flush()

        show_notes = (
            "<h3>Topics</h3>"
            "<ul>"
            '<li>(00:01:00) <a href="https://kernel.org/seccomp">Seccomp BPF Filtering</a> '
            "— Deep dive into syscall filtering across worker processes.</li>"
            '<li>(00:05:00) <a href="https://example.org/cache">Audio Cache Eviction</a> '
            "— How LRU caps and free-space floors bound disk usage.</li>"
            "</ul>"
        )
        item = Item(
            id=uuid.uuid4(),
            feed_id=feed.id,
            guid=f"pod-guid-{uuid.uuid4().hex[:8]}",
            raw_url=f"https://pod.example.net/ep/{uuid.uuid4().hex[:8]}",
            canonical_url=f"https://pod.example.net/ep/{uuid.uuid4().hex[:8]}",
            title="Ep 99: Systems Hardening",
            author="Host",
            published_at=now - timedelta(minutes=5),
            fetched_at=now - timedelta(minutes=5),
            raw_summary=show_notes,
            extracted_text=(
                "Episode chapters: 00:01:00 Seccomp BPF Filtering. 00:05:00 Audio Cache."
            ),
            extraction_status="ok",
            enclosure_url="https://cdn.example.net/ep99.mp3",
            enclosure_type="audio/mpeg",
            transcript_status="ready" if with_transcript else "none",
            state="unread",
            is_starred=False,
            read_state_updated_at=now,
            starred_updated_at=now,
        )
        session.add(item)
        await session.flush()

        if with_transcript:
            seg1 = (
                "Seccomp BPF filtering enforces kernel-level network isolation across forked "
                "ffprobe and ffmpeg child processes blocking TCP, UDP, io_uring, and x32 syscalls "
                "while allowing AF_UNIX sockets for local IPC."
            )
            seg2 = (
                "Audio cache eviction protects starred episodes and active jobs while enforcing "
                "the configured free space floor and gigabyte LRU cap cleanly across restarts."
            )
            full_t = f"{seg1} {seg2}"
            session.add(
                ItemTranscript(
                    id=uuid.uuid4(),
                    item_id=item.id,
                    is_current=True,
                    source="local",
                    engine="whisper.cpp",
                    model="large-v3-turbo-q8_0",
                    language="en",
                    audio_duration_s=600.0,
                    word_count=len(full_t.split()),
                    char_count=len(full_t),
                    segment_count=2,
                    text=full_t,
                    segments=[
                        {"start_ms": 58_000, "end_ms": 180_000, "text": seg1, "speaker": "Host"},
                        {"start_ms": 298_000, "end_ms": 420_000, "text": seg2, "speaker": "Guest"},
                    ],
                    quality_flags=[],
                    created_at=now,
                )
            )
        if with_enrichment:
            default_entries = (
                digest_entries
                if digest_entries is not None
                else [
                    {
                        "entry_id": "e_seccomp",
                        "ordinal": 0,
                        "section": "Chapters",
                        "headline": "Seccomp BPF Filtering",
                        "source_excerpt": "Deep dive into syscall filtering.",
                        "gist": "Old headline gist.",
                        "text_source": "feed_html",
                        "gist_source": "llm_batch",
                        "relevance_tier": 3,
                        "relevance_rationale": "Initial headline tier.",
                        "timestamp_seconds": 60,
                        "links": [],
                        "sponsored": False,
                    },
                    {
                        "entry_id": "e_cache",
                        "ordinal": 1,
                        "section": "Chapters",
                        "headline": "Audio Cache Eviction",
                        "source_excerpt": "How LRU caps bound disk usage.",
                        "gist": "Old cache gist.",
                        "text_source": "feed_html",
                        "gist_source": "llm_batch",
                        "relevance_tier": 3,
                        "relevance_rationale": "Initial cache tier.",
                        "timestamp_seconds": 300,
                        "links": [],
                        "sponsored": False,
                    },
                ]
            )
            session.add(
                ItemEnrichment(
                    item_id=item.id,
                    model_name="qwen-test",
                    status="completed",
                    tldr="Initial episode TLDR.",
                    takeaways=["Initial takeaway"],
                    depth_type="discussion",
                    relevance_tier=3,
                    relevance_rationale="Initial.",
                    digest_entries=default_entries,
                    is_current=True,
                )
            )
        await sync_log.record(
            session,
            [SyncEvent("feed", feed.id, "upsert"), SyncEvent("item", item.id, "upsert")],
        )
        await session.commit()
        return feed.id, item.id


@pytest.mark.asyncio
async def test_1i_enrich_item_with_existing_transcript_tier_lock_and_unlocked(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """enrich_item uses TranscriptDigestSource for both digest_transcript_tiers=False/True."""
    llm = _StubDigestLLM(transcript_tier=5, headline_tier=3)

    # Case 1: digest_transcript_tiers = False (tier lock preserves headline tier=3, transcript gist)
    _, item_locked = await _seed_podcast_with_transcript(session_factory, with_enrichment=False)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="enrich_item",
            dedupe_key=f"enrich_item:{item_locked}",
            payload={"item_id": str(item_locked)},
            item_id=item_locked,
            priority=10,
        )
        await session.commit()
    async with session_factory() as session:
        job1 = await claim_next_job(session, worker_id="w-cov", job_types=("enrich_item",))
        await session.commit()
    assert job1 is not None
    res1 = await ei_mod.run_enrich_item(
        session_factory,
        llm,
        job=job1,
        worker_id="w-cov",
        claimed_attempt=job1.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert res1.metric_status == "ok"
    async with session_factory() as session:
        enr1 = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_locked, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        entries1 = enr1.digest_entries or []
        assert len(entries1) >= 2
        assert all(e["gist_source"] == "transcript" for e in entries1)
        assert all(e["relevance_tier"] == 3 for e in entries1)

    # Case 2: digest_transcript_tiers = True (updates tier=5 from transcript directly)
    async with session_factory() as session:
        app_s = await session.get(AppSettings, 1)
        assert app_s is not None
        app_s.digest_transcript_tiers = True
        await sync_log.record(
            session,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        await session.commit()

    _, item_unlocked = await _seed_podcast_with_transcript(session_factory, with_enrichment=False)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="enrich_item",
            dedupe_key=f"enrich_item:{item_unlocked}",
            payload={"item_id": str(item_unlocked)},
            item_id=item_unlocked,
            priority=10,
        )
        await session.commit()
    async with session_factory() as session:
        job2 = await claim_next_job(session, worker_id="w-cov", job_types=("enrich_item",))
        await session.commit()
    assert job2 is not None
    res2 = await ei_mod.run_enrich_item(
        session_factory,
        llm,
        job=job2,
        worker_id="w-cov",
        claimed_attempt=job2.attempts,
        queue_wait_ms=0,
        started_monotonic=time.monotonic(),
    )
    assert res2.metric_status == "ok"
    async with session_factory() as session:
        enr2 = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_unlocked, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        entries2 = enr2.digest_entries or []
        assert len(entries2) >= 2
        assert all(e["gist_source"] == "transcript" for e in entries2)
        assert all(e["relevance_tier"] == 5 for e in entries2)


@pytest.mark.asyncio
async def test_1i_ground_digest_transcript_all_edge_paths(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Covers skip paths, batch split, parse fail, outage raise, tier-unlock & deleted item."""
    llm_ok = _StubDigestLLM(transcript_tier=5, headline_tier=3)

    # 1. item_id=None -> skipped
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="ground_digest_transcript",
            dedupe_key="ground:null",
            payload={},
            item_id=None,
        )
        await session.commit()
    async with session_factory() as session:
        j_null = await claim_next_job(
            session, worker_id="w-g", job_types=("ground_digest_transcript",)
        )
        await session.commit()
    assert j_null is not None
    out_null = await ede_mod.run_ground_digest_transcript(
        session_factory,
        llm_ok,
        job=j_null,
        worker_id="w-g",
        claimed_attempt=j_null.attempts,
        queue_wait_ms=0,
    )
    assert out_null.metric_status == "skipped"

    # 2. Missing item / non-digest feed / missing enrichment / missing transcript / 0 candidates
    _, item_art = await _seed_podcast_with_transcript(session_factory, content_kind="article")
    _, item_no_enr = await _seed_podcast_with_transcript(session_factory, with_enrichment=False)
    _, item_no_tr = await _seed_podcast_with_transcript(session_factory, with_transcript=False)
    _, item_no_cands = await _seed_podcast_with_transcript(
        session_factory,
        digest_entries=[
            {
                "entry_id": "e_spon",
                "headline": "Sponsor",
                "sponsored": True,
                "timestamp_seconds": 60,
            },
            {
                "entry_id": "e_dd",
                "headline": "Already Dig Deeper",
                "gist_source": "dig_deeper",
                "timestamp_seconds": 60,
            },
            {"entry_id": "e_nots", "headline": "No TS", "timestamp_seconds": None},
        ],
    )
    for idx, iid in enumerate((item_art, item_no_enr, item_no_tr, item_no_cands)):
        async with session_factory() as session:
            await enqueue_job(
                session,
                job_type="ground_digest_transcript",
                dedupe_key=f"ground:skip:{idx}:{iid}",
                payload={"item_id": str(iid)},
                item_id=iid,
            )
            await session.commit()
        async with session_factory() as session:
            j = await claim_next_job(
                session, worker_id="w-g", job_types=("ground_digest_transcript",)
            )
            await session.commit()
        assert j is not None
        out = await ede_mod.run_ground_digest_transcript(
            session_factory,
            llm_ok,
            job=j,
            worker_id="w-g",
            claimed_attempt=j.attempts,
            queue_wait_ms=0,
        )
        assert out.metric_status == "skipped"

    # 3. Recursive batch split (>=2 entries fails once, splits into 1+1 and succeeds!) + tier unlock
    async with session_factory() as session:
        app_s = await session.get(AppSettings, 1)
        assert app_s is not None
        app_s.digest_transcript_tiers = True
        await sync_log.record(
            session,
            [
                SyncEvent(
                    "app_settings", uuid.UUID("00000000-0000-0000-0000-000000000001"), "upsert"
                )
            ],
        )
        await session.commit()

    _, item_split = await _seed_podcast_with_transcript(session_factory)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="ground_digest_transcript",
            dedupe_key=f"ground:split:{item_split}",
            payload={"item_id": str(item_split)},
            item_id=item_split,
        )
        await session.commit()
    async with session_factory() as session:
        j_split = await claim_next_job(
            session, worker_id="w-g", job_types=("ground_digest_transcript",)
        )
        await session.commit()
    assert j_split is not None
    llm_split = _StubDigestLLM(fail_batch_size_ge=2, transcript_tier=5)
    out_split = await ede_mod.run_ground_digest_transcript(
        session_factory,
        llm_split,
        job=j_split,
        worker_id="w-g",
        claimed_attempt=j_split.attempts,
        queue_wait_ms=0,
    )
    assert out_split.metric_status == "ok"
    assert out_split.entries_updated == 2
    assert llm_split.digest_calls == 3  # 1 failed batch of 2 + 2 single-entry calls

    # 4. Single-entry parse failure -> failed job + LLMUnavailableError propagates
    _, item_fail = await _seed_podcast_with_transcript(session_factory)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="ground_digest_transcript",
            dedupe_key=f"ground:fail:{item_fail}",
            payload={"item_id": str(item_fail)},
            item_id=item_fail,
        )
        await session.commit()
    async with session_factory() as session:
        j_fail = await claim_next_job(
            session, worker_id="w-g", job_types=("ground_digest_transcript",)
        )
        await session.commit()
    assert j_fail is not None
    out_fail = await ede_mod.run_ground_digest_transcript(
        session_factory,
        _StubDigestLLM(
            fail_exc=EnrichmentParseError("bad json", parse_retries=1, metrics=_fake_metrics())
        ),
        job=j_fail,
        worker_id="w-g",
        claimed_attempt=j_fail.attempts,
        queue_wait_ms=0,
    )
    assert out_fail.metric_status == "failed"

    _, item_unavail = await _seed_podcast_with_transcript(session_factory)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="ground_digest_transcript",
            dedupe_key=f"ground:unavail:{item_unavail}",
            payload={"item_id": str(item_unavail)},
            item_id=item_unavail,
        )
        await session.commit()
    async with session_factory() as session:
        j_unavail = await claim_next_job(
            session, worker_id="w-g", job_types=("ground_digest_transcript",)
        )
        await session.commit()
    assert j_unavail is not None
    with pytest.raises(LLMUnavailableError):
        await ede_mod.run_ground_digest_transcript(
            session_factory,
            _StubDigestLLM(fail_exc=LLMUnavailableError("down")),
            job=j_unavail,
            worker_id="w-g",
            claimed_attempt=j_unavail.attempts,
            queue_wait_ms=0,
        )

    # 5. Item deleted mid-flight before commit lock -> skipped + lease_lost
    _, item_del = await _seed_podcast_with_transcript(session_factory)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="ground_digest_transcript",
            dedupe_key=f"ground:del:{item_del}",
            payload={"item_id": str(item_del)},
            item_id=item_del,
        )
        await session.commit()
    async with session_factory() as session:
        j_del = await claim_next_job(
            session, worker_id="w-g", job_types=("ground_digest_transcript",)
        )
        await session.commit()
    assert j_del is not None

    async def _delete_item() -> None:
        async with session_factory() as s:
            row = await s.get(Item, item_del)
            if row is not None:
                await s.delete(row)
                await sync_log.record(s, [SyncEvent("item", item_del, "delete")])
                await s.commit()

    out_del = await ede_mod.run_ground_digest_transcript(
        session_factory,
        llm_ok,
        job=j_del,
        worker_id="w-g",
        claimed_attempt=j_del.attempts,
        queue_wait_ms=0,
        on_before_commit_lock=_delete_item,
    )
    assert out_del.metric_status == "skipped" and out_del.lease_lost is True


@pytest.mark.asyncio
async def test_1i_llm_slot_transcriber_and_grounding_executors_drain_and_daemon(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers execute_ground_digest_transcript_with_breaker, execute_transcribe_audio_with_breaker,
    drain_llm_slot_once and run_llm_daemon_loop for 1i jobs + transcriber breaker recovery."""
    _, item_id = await _seed_podcast_with_transcript(session_factory)
    counters = _DummyCounters()

    # 1. execute_ground_digest_transcript_with_breaker: ok + all outage classes + unexpected error
    async def _enqueue_and_claim(jtype: str, key: str) -> Job:
        async with session_factory() as session:
            await enqueue_job(
                session,
                job_type=jtype,
                dedupe_key=key,
                payload={"item_id": str(item_id)},
                item_id=item_id,
                priority=10,
            )
            await session.commit()
        async with session_factory() as session:
            j = await claim_next_job(session, worker_id="w-slot", job_types=(jtype,))
            await session.commit()
        assert j is not None
        return j

    j_g_ok = await _enqueue_and_claim("ground_digest_transcript", "g:ok")
    chat_b = LLMCircuitBreaker()
    assert (
        await execute_ground_digest_transcript_with_breaker(
            session_factory,
            _StubDigestLLM(),
            job=j_g_ok,
            worker_id="w-slot",
            breaker=chat_b,
            counters=counters,
        )
        is None
    )

    for idx, (exc, expected_reason) in enumerate(
        (
            (LLMUnconfiguredError("no url"), "llm_unconfigured"),
            (LLMModelNotFoundError("no model"), "model_missing"),
            (LLMAuthError("401"), "auth_failed"),
            (LLMConfigOverflowError("ctx"), "config_overflow"),
            (LLMUnavailableError("conn"), "llm_unavailable"),
        )
    ):
        jg = await _enqueue_and_claim("ground_digest_transcript", f"g:out:{idx}")
        b_local = LLMCircuitBreaker()
        reason = await execute_ground_digest_transcript_with_breaker(
            session_factory,
            _StubDigestLLM(fail_exc=exc),
            job=jg,
            worker_id="w-slot",
            breaker=b_local,
            counters=counters,
        )
        assert reason == expected_reason

    jg_boom = await _enqueue_and_claim("ground_digest_transcript", "g:boom")
    assert (
        await execute_ground_digest_transcript_with_breaker(
            session_factory,
            _StubDigestLLM(fail_exc=RuntimeError("unexpected")),
            job=jg_boom,
            worker_id="w-slot",
            breaker=LLMCircuitBreaker(),
            counters=counters,
        )
        is None
    )
    assert counters.jobs_failed >= 1

    # 2. execute_transcribe_audio_with_breaker: ok with counters, CancelledError, outages,
    #    half-open poison-trial guard clearing breaker, and unexpected error
    fake_outcome_or_exc: list[Any] = [ta_mod.TranscribeAudioOutcome(status="ok", duration_ms=250)]

    async def _mock_run_transcribe(*_args: Any, **_kwargs: Any) -> ta_mod.TranscribeAudioOutcome:
        val = fake_outcome_or_exc[0]
        if isinstance(val, BaseException):
            raise val
        return val

    monkeypatch.setattr("smartrss.worker.llm_slot.run_transcribe_audio", _mock_run_transcribe)

    dummy_tr = TranscriberAdapter(
        Settings(TRANSCRIBER_BASE_URL="http://172.17.0.1:8178", TRANSCRIBER_VAD_AVAILABLE=True)
    )
    jt_ok = await _enqueue_and_claim("transcribe_audio", "t:ok")
    tb = LLMCircuitBreaker()
    assert (
        await execute_transcribe_audio_with_breaker(
            session_factory,
            dummy_tr,
            job=jt_ok,
            worker_id="w-slot",
            transcriber_breaker=tb,
            counters=counters,
        )
        is None
    )
    assert counters.audio_transcribed == 1
    assert counters.total_audio_gpu_ms == 250

    # Failed outcome increments counters.jobs_failed
    fake_outcome_or_exc[0] = ta_mod.TranscribeAudioOutcome(status="failed", duration_ms=10)
    jt_fail_out = await _enqueue_and_claim("transcribe_audio", "t:fail_out")
    await execute_transcribe_audio_with_breaker(
        session_factory,
        dummy_tr,
        job=jt_fail_out,
        worker_id="w-slot",
        transcriber_breaker=tb,
        counters=counters,
    )

    # CancelledError resets transcript_status to queued and re-raises
    fake_outcome_or_exc[0] = asyncio.CancelledError()
    jt_cancel = await _enqueue_and_claim("transcribe_audio", "t:cancel")
    with pytest.raises(asyncio.CancelledError):
        await execute_transcribe_audio_with_breaker(
            session_factory,
            dummy_tr,
            job=jt_cancel,
            worker_id="w-slot",
            transcriber_breaker=tb,
            counters=counters,
        )

    # All 4 outage exception classes
    for idx, (exc, expected_r) in enumerate(
        (
            (TranscriberUnconfiguredError("no"), "transcriber_unconfigured"),
            (TranscriberAuthError("401"), "transcriber_auth_failed"),
            (TranscriberConfigError("no vad"), "transcriber_config_error"),
            (TranscriberUnavailableError("503"), "transcriber_unavailable"),
        )
    ):
        fake_outcome_or_exc[0] = exc
        jt_o = await _enqueue_and_claim("transcribe_audio", f"t:out:{idx}")
        tb_o = LLMCircuitBreaker()
        r = await execute_transcribe_audio_with_breaker(
            session_factory,
            dummy_tr,
            job=jt_o,
            worker_id="w-slot",
            transcriber_breaker=tb_o,
            counters=counters,
        )
        assert r == expected_r

    # Half-open poison-trial guard: Class-2 item timeout while half_open closes breaker!
    tb_ho = LLMCircuitBreaker()
    tb_ho.record_outage(reason="transcriber_unavailable", error="down")
    tb_ho.enter_half_open()
    assert tb_ho.half_open is True
    fake_outcome_or_exc[0] = TranscriberItemTimeoutError("slow episode")
    jt_ho = await _enqueue_and_claim("transcribe_audio", "t:ho_timeout")
    await execute_transcribe_audio_with_breaker(
        session_factory,
        dummy_tr,
        job=jt_ho,
        worker_id="w-slot",
        transcriber_breaker=tb_ho,
        counters=counters,
    )
    assert tb_ho.is_open is False and tb_ho.half_open is False

    # Unexpected RuntimeError fails cleanly
    fake_outcome_or_exc[0] = RuntimeError("weird crash")
    jt_boom = await _enqueue_and_claim("transcribe_audio", "t:boom")
    await execute_transcribe_audio_with_breaker(
        session_factory,
        dummy_tr,
        job=jt_boom,
        worker_id="w-slot",
        transcriber_breaker=LLMCircuitBreaker(),
        counters=counters,
    )

    # 3. drain_llm_slot_once draining ground_digest_transcript + transcribe_audio (ok & outage)
    # Clean residual jobs first
    async with session_factory() as session:
        await session.execute(sa.delete(Job))
        await session.commit()

    fake_outcome_or_exc[0] = ta_mod.TranscribeAudioOutcome(status="ok", duration_ms=100)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="ground_digest_transcript",
            dedupe_key="drain:g1",
            payload={"item_id": str(item_id)},
            item_id=item_id,
        )
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key="drain:t1",
            payload={"item_id": str(item_id)},
            item_id=item_id,
        )
        await session.commit()

    cfg = Settings(
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="qwen-test",
        LLM_EMBED_MODEL="",
        TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
    )
    io_done = asyncio.Event()
    io_done.set()
    drain_res = await run_llm_once_slot(
        db_engine,
        session_factory,
        _StubDigestLLM(),
        worker_id="w-drain",
        deadline=time.monotonic() + 30.0,
        work_changed=asyncio.Event(),
        io_done=io_done,
        allowed_job_types=("ground_digest_transcript", "transcribe_audio"),
        settings=cfg,
        transcriber_adapter=dummy_tr,
        counters=counters,
    )
    assert drain_res.timed_out is False

    # Outage gating inside run_llm_once_slot for both ground_digest_transcript & transcribe_audio
    fake_outcome_or_exc[0] = TranscriberUnavailableError("503")
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="ground_digest_transcript",
            dedupe_key="drain:g_out",
            payload={"item_id": str(item_id)},
            item_id=item_id,
        )
        await enqueue_job(
            session,
            job_type="transcribe_audio",
            dedupe_key="drain:t_out",
            payload={"item_id": str(item_id)},
            item_id=item_id,
        )
        await session.commit()
    drain_out = await run_llm_once_slot(
        db_engine,
        session_factory,
        _StubDigestLLM(fail_exc=LLMUnavailableError("ollama down")),
        worker_id="w-drain2",
        deadline=time.monotonic() + 30.0,
        work_changed=asyncio.Event(),
        io_done=io_done,
        allowed_job_types=(
            "enrich_item",
            "enrich_digest_entry",
            "ground_digest_transcript",
            "transcribe_audio",
        ),
        settings=cfg,
        transcriber_adapter=dummy_tr,
        counters=counters,
    )
    assert "transcribe_audio" in drain_out.gated_job_types
    assert "ground_digest_transcript" in drain_out.gated_job_types

    # 4. run_llm_daemon_loop transcriber breaker probe (unhealthy -> re-open -> half-open)
    health_seq = ["down", "ok"]

    class _HealthTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            st = health_seq.pop(0) if health_seq else "ok"
            if st == "down":
                return httpx.Response(
                    503, json={"error": {"message": "Loading model"}}, request=request
                )
            return httpx.Response(200, json={"status": "ok"}, request=request)

    probe_tr = TranscriberAdapter(
        Settings(TRANSCRIBER_BASE_URL="http://172.17.0.1:8178"),
        transport=_HealthTransport(),
    )
    daemon_tb = LLMCircuitBreaker()
    daemon_tb.record_outage(reason="transcriber_unavailable", error="initial")
    daemon_tb.next_probe_mono = 0.0  # trigger immediate probe

    stop = asyncio.Event()

    async def _stop_soon() -> None:
        await asyncio.sleep(0.25)
        daemon_tb.next_probe_mono = 0.0
        await asyncio.sleep(0.25)
        stop.set()

    class _UnconfiguredLLM(_StubDigestLLM):
        @property
        def configured(self) -> bool:
            return False

    async with probe_tr:
        stopper = asyncio.create_task(_stop_soon())
        await run_llm_daemon_loop(
            db_engine,
            session_factory,
            _UnconfiguredLLM(),
            worker_id="w-daemon",
            stop=stop,
            settings=Settings(
                LLM_BASE_URL="http://127.0.0.1:11434",
                LLM_EMBED_MODEL="",
                TRANSCRIBER_BASE_URL="http://172.17.0.1:8178",
            ),
            transcriber_breaker=daemon_tb,
            transcriber_adapter=probe_tr,
            idle_poll_seconds=0.05,
        )
        await stopper
    assert daemon_tb.half_open is True or daemon_tb.is_open is False


@pytest.mark.asyncio
async def test_1i_eval_runner_digest_edge_paths_and_export_filters(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Covers EvalRunner.run_digest_eval (exclusive lock, timeout, max_duration, error, cancel)
    and export_digest_eval_dataset (feed_id filter, sponsored/missing-ts/short-window/limit)."""
    feed_id, item_id = await _seed_podcast_with_transcript(
        session_factory,
        digest_entries=[
            {
                "entry_id": "e_spon",
                "headline": "Sponsor",
                "sponsored": True,
                "timestamp_seconds": 60,
            },
            {"entry_id": "e_nots", "headline": "No TS", "timestamp_seconds": None},
            {"entry_id": "", "headline": "", "timestamp_seconds": 60},
            {"entry_id": "e_short", "headline": "Short Win", "timestamp_seconds": 9999},
            {
                "entry_id": "e_seccomp",
                "headline": "Seccomp BPF Filtering",
                "source_excerpt": "Syscall filtering.",
                "relevance_tier": 3,
                "timestamp_seconds": 60,
                "links": [{"url": "https://kernel.org/seccomp", "domain": "kernel.org"}],
            },
            {
                "entry_id": "e_cache",
                "headline": "Audio Cache Eviction",
                "source_excerpt": "LRU disk caps.",
                "relevance_tier": 4,
                "timestamp_seconds": 300,
                "links": [],
            },
        ],
    )

    async with session_factory() as session:
        ds_filtered = await export_digest_eval_dataset(session, feed_id=feed_id, limit=1)
    assert len(ds_filtered.cases) == 1
    assert ds_filtered.cases[0].entry_id == "e_seccomp"

    rated_case = DigestEvalCase(
        item_id=item_id,
        feed_id=feed_id,
        feed_title="Systems Podcast",
        item_title="Ep 99",
        content_kind="podcast",
        entry_id="e_seccomp",
        headline="Seccomp BPF Filtering",
        source_excerpt="Syscall filtering.",
        link_domains=["kernel.org"],
        timestamp_seconds=60,
        transcript_window="Seccomp BPF blocks TCP and io_uring across forked ffmpeg processes.",
        owner_tier=5,
        stored_tier=3,
    )
    dataset = DigestEvalDataset(
        dataset_version="1i-v1",
        source="fixture",
        exported_at=datetime.now(UTC),
        highlight_tier=4,
        cases=[rated_case],
        feed_instructions={str(feed_id): "Focus on kernel security."},
    )

    # 1. Exclusive lock success
    runner_ok = EvalRunner(_StubDigestLLM(), engine=db_engine)
    rep_excl = await runner_ok.run_digest_eval(
        dataset, interest_profile_markdown="Focus on security.", exclusive_lock=True
    )
    assert rep_excl.completed is True
    assert len(rep_excl.cases) == 1

    # 2. Exclusive lock max_duration immediate abort
    rep_dur_excl = await runner_ok.run_digest_eval(
        dataset, exclusive_lock=True, max_duration_seconds=0.0
    )
    assert rep_dur_excl.completed is False and rep_dur_excl.abort_reason == "max_duration"

    # 3. Per-case max_duration immediate abort
    rep_dur_pc = await runner_ok.run_digest_eval(
        dataset, exclusive_lock=False, max_duration_seconds=0.0
    )
    assert rep_dur_pc.completed is False and rep_dur_pc.abort_reason == "max_duration"

    # 4. Lock held by another session -> lock_timeout in both exclusive & per-case modes
    async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as held:
        assert held is True
        rep_lt_excl = await runner_ok.run_digest_eval(
            dataset, exclusive_lock=True, lock_wait_seconds=0.05, lock_poll_interval=0.02
        )
        assert rep_lt_excl.completed is False and rep_lt_excl.abort_reason == "lock_timeout"

        rep_lt_pc = await runner_ok.run_digest_eval(
            dataset,
            exclusive_lock=False,
            lock_wait_seconds=0.05,
            lock_poll_interval=0.02,
            max_duration_seconds=10.0,
        )
        assert rep_lt_pc.completed is False and rep_lt_pc.abort_reason == "lock_timeout"

    # 5. LLM batch error recorded gracefully on predictions + CancelledError handled as interrupted
    runner_err = EvalRunner(_StubDigestLLM(fail_exc=RuntimeError("llm boom")), engine=db_engine)
    rep_err = await runner_err.run_digest_eval(dataset, exclusive_lock=False)
    assert rep_err.completed is True
    assert rep_err.cases[0].headline_error is not None

    runner_cancel = EvalRunner(_StubDigestLLM(fail_exc=asyncio.CancelledError()), engine=db_engine)
    rep_cancel = await runner_cancel.run_digest_eval(dataset, exclusive_lock=False)
    assert rep_cancel.completed is False and rep_cancel.abort_reason == "interrupted"

    # Keep unused json import avoided or used cleanly
    assert json.loads(rep_excl.model_dump_json())["completed"] is True


@pytest.mark.asyncio
async def test_1i_zero_link_podcast_dig_deeper_transcript_synthesis_and_ground_fence(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """0-link podcast Dig Deeper synthesizes from current transcript window; missing item &
    superseded enrichment commit fence skip cleanly without clobbering."""
    llm = _StubDigestLLM()
    _, item_id = await _seed_podcast_with_transcript(session_factory)

    # 1. 0-link podcast Dig Deeper (zero ResearchSource rows, transcript window drives synthesis)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="enrich_digest_entry",
            dedupe_key=f"ede:tr:{item_id}:e_seccomp",
            payload={"item_id": str(item_id), "entry_id": "e_seccomp"},
            item_id=item_id,
            priority=10,
        )
        await session.commit()
    async with session_factory() as session:
        j_ede = await claim_next_job(session, worker_id="w-ede", job_types=("enrich_digest_entry",))
        await session.commit()
    assert j_ede is not None
    out_ede = await ede_mod.run_enrich_digest_entry(
        session_factory,
        llm,
        job=j_ede,
        worker_id="w-ede",
        claimed_attempt=j_ede.attempts,
        queue_wait_ms=0,
    )
    assert out_ede.metric_status == "ok"

    async with session_factory() as session:
        enr = (
            await session.execute(
                sa.select(ItemEnrichment).where(
                    ItemEnrichment.item_id == item_id, ItemEnrichment.is_current.is_(True)
                )
            )
        ).scalar_one()
        sec = next(e for e in (enr.digest_entries or []) if e["entry_id"] == "e_seccomp")
        assert sec["gist_source"] == "transcript"
        assert sec["text_source"] == "transcript"
        assert "seccomp BPF" in (sec.get("research_context") or "")

    # 2. Item deleted after job claimed in run_enrich_digest_entry & run_ground_digest_transcript
    for jtype in ("enrich_digest_entry", "ground_digest_transcript"):
        _, doomed_id = await _seed_podcast_with_transcript(session_factory)
        async with session_factory() as session:
            await enqueue_job(
                session,
                job_type=jtype,
                dedupe_key=f"ghost:{jtype}:{doomed_id}",
                payload={"item_id": str(doomed_id), "entry_id": "e_seccomp"},
                item_id=doomed_id,
            )
            await session.commit()
        async with session_factory() as session:
            jg = await claim_next_job(session, worker_id="w-ede", job_types=(jtype,))
            await session.commit()
        assert jg is not None
        async with session_factory() as session:
            row = await session.get(Item, doomed_id)
            if row is not None:
                await session.delete(row)
                await sync_log.record(session, [SyncEvent("item", doomed_id, "delete")])
                await session.commit()
        if jtype == "enrich_digest_entry":
            res_g = await ede_mod.run_enrich_digest_entry(
                session_factory,
                llm,
                job=jg,
                worker_id="w-ede",
                claimed_attempt=jg.attempts,
                queue_wait_ms=0,
            )
            assert res_g.metric_status == "skipped"
        else:
            res_gt = await ede_mod.run_ground_digest_transcript(
                session_factory,
                llm,
                job=jg,
                worker_id="w-ede",
                claimed_attempt=jg.attempts,
                queue_wait_ms=0,
            )
            assert res_gt.metric_status == "skipped"

    # 3. Superseded enrichment mid-flight in run_ground_digest_transcript -> skipped cleanly
    _, item_sup = await _seed_podcast_with_transcript(session_factory)
    async with session_factory() as session:
        await enqueue_job(
            session,
            job_type="ground_digest_transcript",
            dedupe_key=f"ground:sup:{item_sup}",
            payload={"item_id": str(item_sup)},
            item_id=item_sup,
        )
        await session.commit()
    async with session_factory() as session:
        j_sup = await claim_next_job(
            session, worker_id="w-ede", job_types=("ground_digest_transcript",)
        )
        await session.commit()
    assert j_sup is not None

    async def _replace_enrichment() -> None:
        async with session_factory() as s:
            old = (
                await s.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == item_sup, ItemEnrichment.is_current.is_(True)
                    )
                )
            ).scalar_one()
            old.is_current = False
            await s.flush()
            s.add(
                ItemEnrichment(
                    item_id=item_sup,
                    model_name="qwen-new",
                    status="completed",
                    tldr="Newer enrichment.",
                    takeaways=["Fresh"],
                    depth_type="discussion",
                    relevance_tier=5,
                    relevance_rationale="Fresh",
                    digest_entries=[],
                    is_current=True,
                )
            )
            await sync_log.record(s, [SyncEvent("item", item_sup, "upsert")])
            await s.commit()

    out_sup = await ede_mod.run_ground_digest_transcript(
        session_factory,
        llm,
        job=j_sup,
        worker_id="w-ede",
        claimed_attempt=j_sup.attempts,
        queue_wait_ms=0,
        on_before_commit_lock=_replace_enrichment,
    )
    assert out_sup.metric_status == "skipped" and out_sup.entries_updated == 0
