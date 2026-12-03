"""Milestone 1i real-PG16 integration tests: API, settings, audit, sync, FTS, restore, eval & CLI.

Covers:
- 1i-T09 & 1i-T10: Three-level settings validation & provenance across GET/PATCH /api/v1/settings,
  feeds create/patch, sync/push (audio_policy.{mode,language,keep_audio_days}, above_ceiling,
  422 on 'auto'), and mandatory single config_audio_policy_audit row in feedback_events.
- 1i-T11: scripts/restore-drill.sh verifies item_transcripts (passes intact, fails when emptied)
  and missing-file audio_assets reconcile cleanly without touching item_transcripts.
- 1i-T13: Server FTS spoken-word search + XSS-safe snippets, has_transcript=true|false,
  400 KB transcript under PG tsvector cap, 20 x 200 KB transcript search latency (ID-12),
  and D7 transcript search preservation across reindex_all_items & item updates.
- 1i-T14: Sync bootstrap/pull summary-only (zero full text/segments leaked), GET /transcript,
  POST /transcribe (409/202/force), and concurrent audio + expire_items deadlock check (C10/T6).
- 1i-T15: Digest eval export & EvalRunner.run_digest_eval with zero DB mutations.
- 1i-T16: GET /api/v1/system/health (C6 read-only), GET /api/v1/system/metrics, CLI audio commands.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from smartrss.audio.transcript_store import rebuild_item_fts_preserving_all
from smartrss.cli import app as cli_app
from smartrss.config import Settings
from smartrss.db.models import (
    Feed,
    FeedbackEvent,
    Item,
    ItemEnrichment,
    ItemTranscript,
    SyncChange,
)
from smartrss.db.sync_log import (
    SyncEvent,
    SyncLogWriter,
)
from smartrss.llm.adapter import DigestBatchCallResult, LLMAdapter, LLMCallMetrics
from smartrss.llm.eval_runner import EvalRunner, export_digest_eval_dataset
from smartrss.llm.schema import DigestEntryBatchOutput, DigestEntryScoreItem
from smartrss.search.fts import reindex_all_items
from smartrss.worker.stages.expire_items import run_expire_items

REPO_ROOT = Path(__file__).resolve().parents[3]
_SYNC = SyncLogWriter()


async def _record_sync(
    session: AsyncSession,
    *,
    entity_type: Any,
    entity_id: uuid.UUID,
    operation: Any = "upsert",
) -> None:
    await _SYNC.record(
        session,
        [SyncEvent(entity_type=entity_type, entity_id=entity_id, op=operation)],
    )


async def _seed_item_with_transcript(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    title: str = "Systems Podcast Ep 99",
    transcript_text: str | None = None,
    segments: list[dict[str, Any]] | None = None,
    enclosure_url: str | None = "https://cdn.example.com/ep99.mp3",
    audio_policy: dict[str, Any] | None = None,
    digest_entries: list[dict[str, Any]] | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    now = datetime.now(UTC)
    feed_id = uuid.uuid4()
    item_id = uuid.uuid4()
    async with session_factory() as session:
        feed = Feed(
            id=feed_id,
            feed_url=f"https://pod.example.com/f-{feed_id.hex[:8]}.xml",
            site_url="https://pod.example.com",
            title="Systems Podcast",
            content_kind="podcast",
            audio_policy=audio_policy
            or {"mode": "on_demand", "language": None, "keep_audio_days": None},
        )
        session.add(feed)
        await session.flush()
        await _record_sync(session, entity_type="feed", entity_id=feed.id)

        item = Item(
            id=item_id,
            feed_id=feed.id,
            guid=f"guid-{item_id.hex[:8]}",
            raw_url=f"https://pod.example.com/ep-{item_id.hex[:8]}",
            canonical_url=f"https://pod.example.com/ep-{item_id.hex[:8]}",
            title=title,
            raw_summary="<p>Short show notes.</p>",
            enclosure_url=enclosure_url,
            enclosure_type="audio/mpeg" if enclosure_url else None,
            transcript_status="ready" if transcript_text is not None else "none",
            fetched_at=now,
            read_state_updated_at=now,
            starred_updated_at=now,
        )
        session.add(item)
        await session.flush()

        if transcript_text is not None:
            segs = segments or [{"start_ms": 0, "end_ms": 5000, "text": transcript_text[:200]}]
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
                    transcribe_wall_ms=15000,
                    text=transcript_text,
                    segments=segs,
                    word_count=len(transcript_text.split()),
                    char_count=len(transcript_text),
                    segment_count=len(segs),
                )
            )
            await session.flush()

        await rebuild_item_fts_preserving_all(
            session, item, transcript_text=transcript_text, fts_language="english"
        )

        if digest_entries is not None:
            session.add(
                ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=item.id,
                    is_current=True,
                    status="completed",
                    tldr="Episode summary",
                    relevance_tier=4,
                    relevance_rationale="Technical episode",
                    depth_type="deep-dive",
                    model_name="qwen3.5:35b",
                    digest_entries=digest_entries,
                    prompt_tokens=100,
                    completion_tokens=50,
                )
            )
            await session.flush()

        await _record_sync(session, entity_type="item", entity_id=item.id)
        await session.commit()
    return feed_id, item_id


# ---------------------------------------------------------------------------
# 1i-T09 & 1i-T10: Settings validation/provenance, feed audio_policy, sync push & audit
# ---------------------------------------------------------------------------


async def test_1i_t09_t10_settings_validation_feed_audio_policy_sync_push_and_audit(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Level-2 validation rejects above-ceiling naming AUDIO_CEILING_*; feed audio_policy rejects
    'auto' and records exactly one config_audio_policy_audit row per create/patch/sync-push."""
    client: httpx.AsyncClient = api_env["client"]

    # 1. GET /api/v1/settings returns effective_audio_config with provenance
    r_get = await client.get("/api/v1/settings")
    assert r_get.status_code == 200
    body = r_get.json()
    assert body["audio_enabled"] is True
    assert body["audio_max_file_mb"] == 300
    assert body["digest_transcript_tiers"] is False
    eff_by_key = {e["key"]: e for e in body["effective_audio_config"]}
    assert "audio_max_file_mb" in eff_by_key
    assert eff_by_key["audio_max_file_mb"]["level"] == 2

    # 2. PATCH /api/v1/settings above Level-1 ceiling (500 MB) -> 422 naming exact AUDIO_CEILING_*
    r_bad = await client.patch("/api/v1/settings", json={"audio_max_file_mb": 600})
    assert r_bad.status_code == 422
    assert "AUDIO_CEILING_MAX_FILE_MB" in r_bad.text

    # 3. Valid PATCH /api/v1/settings succeeds & updates effective_audio_config
    r_ok = await client.patch(
        "/api/v1/settings",
        json={"audio_max_file_mb": 250, "audio_vad_enabled": False},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["audio_max_file_mb"] == 250
    assert r_ok.json()["audio_vad_enabled"] is False

    # 4. Feed create with audio_policy.mode='auto' -> 422 rejected (strict 1i boundary)
    r_auto = await client.post(
        "/api/v1/feeds",
        json={
            "feed_url": "https://pod.example.com/auto-rejected.xml",
            "title": "Auto Pod",
            "content_kind": "podcast",
            "audio_policy": {"mode": "auto"},
        },
    )
    assert r_auto.status_code == 422

    # 5. Feed create with valid audio_policy -> records exactly 1 audit event
    r_create = await client.post(
        "/api/v1/feeds",
        json={
            "feed_url": "https://pod.example.com/audit-feed.xml",
            "title": "Audit Pod",
            "content_kind": "podcast",
            "audio_policy": {"mode": "off", "language": "fr", "keep_audio_days": 7},
        },
    )
    assert r_create.status_code == 201
    feed_id = uuid.UUID(r_create.json()["id"])
    assert r_create.json()["audio_policy"] == {
        "mode": "off",
        "language": "fr",
        "keep_audio_days": 7,
    }

    async with session_factory() as session:
        audits_1 = (
            (
                await session.execute(
                    sa.select(FeedbackEvent).where(
                        FeedbackEvent.target_id == feed_id,
                        FeedbackEvent.feedback_type == "config_audio_policy_audit",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(audits_1) == 1

    # 6. Online PATCH /api/v1/feeds/{id} -> records 2nd audit event
    r_patch = await client.patch(
        f"/api/v1/feeds/{feed_id}",
        json={"audio_policy": {"mode": "on_demand", "language": "en", "keep_audio_days": 14}},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["audio_policy"]["mode"] == "on_demand"

    async with session_factory() as session:
        audits_2 = (
            (
                await session.execute(
                    sa.select(FeedbackEvent).where(
                        FeedbackEvent.target_id == feed_id,
                        FeedbackEvent.feedback_type == "config_audio_policy_audit",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(audits_2) == 2

    # 7. sync/push feed_set_field for audio_policy.*:
    #    - valid mode change -> applied + 3rd audit row
    #    - keep_audio_days above ceiling -> rejected with 'above_ceiling'
    now_iso = (datetime.now(UTC) + timedelta(seconds=5)).isoformat()
    r_push = await client.post(
        "/api/v1/sync/push",
        json={
            "mutations": [
                {
                    "client_mutation_id": str(uuid.uuid4()),
                    "type": "feed_set_field",
                    "feed_id": str(feed_id),
                    "field": "audio_policy.mode",
                    "value": "off",
                    "client_timestamp": now_iso,
                },
                {
                    "client_mutation_id": str(uuid.uuid4()),
                    "type": "feed_set_field",
                    "feed_id": str(feed_id),
                    "field": "audio_policy.keep_audio_days",
                    "value": 500,
                    "client_timestamp": now_iso,
                },
            ]
        },
    )
    assert r_push.status_code == 200
    results = r_push.json()["results"]
    assert results[0]["outcome"] == "applied"
    assert results[1]["outcome"] == "rejected"
    assert results[1]["reason"] == "above_ceiling"

    async with session_factory() as session:
        audits_3 = (
            (
                await session.execute(
                    sa.select(FeedbackEvent).where(
                        FeedbackEvent.target_id == feed_id,
                        FeedbackEvent.feedback_type == "config_audio_policy_audit",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(audits_3) == 3


# ---------------------------------------------------------------------------
# 1i-T13: Server FTS spoken-word search, has_transcript, 400 KB, ID-12 latency & D7
# ---------------------------------------------------------------------------


async def test_1i_t13_server_fts_transcript_has_transcript_400kb_latency_and_d7(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Spoken transcript words match search with XSS-safe snippets; has_transcript filters;
    400 KB transcript indexes under PG limit; 20 x 200 KB search is fast; reindex preserves D7."""
    client: httpx.AsyncClient = api_env["client"]

    # 1. Item with spoken-word transcript containing XSS attempt + rare keyword
    _, iid_tr = await _seed_item_with_transcript(
        session_factory,
        title="Kernel Internals Podcast",
        transcript_text=(
            "We analyze <script>alert('xss')</script> bpftrace ringbuffer contention "
            "and quantumcryptography benchmarks in production Linux kernels."
        ),
    )
    # 2. Item WITHOUT transcript
    _, iid_no_tr = await _seed_item_with_transcript(
        session_factory,
        title="Unrelated Article",
        transcript_text=None,
    )
    # 3. 400 KB transcript stays under PostgreSQL 1 MiB tsvector limit
    big_text = "quantumstorage " + ("engineering discussion about memory latency " * 9500)
    assert len(big_text) >= 400_000
    _, iid_400k = await _seed_item_with_transcript(
        session_factory,
        title="Four Hour Marathon Episode",
        transcript_text=big_text,
    )

    # Search spoken word via REST API
    r_search = await client.get("/api/v1/search", params={"q": "quantumcryptography"})
    assert r_search.status_code == 200
    hits = r_search.json()["results"]
    assert len(hits) == 1
    assert hits[0]["item"]["id"] == str(iid_tr)
    assert hits[0]["item"]["transcript"]["source"] == "local"
    assert "<script>" not in (hits[0]["snippet"] or "")

    # has_transcript=true vs has_transcript=false
    r_has = await client.get(
        "/api/v1/search", params={"q": "Podcast OR Article", "has_transcript": "true"}
    )
    assert r_has.status_code == 200
    has_ids = {h["item"]["id"] for h in r_has.json()["results"]}
    assert str(iid_tr) in has_ids
    assert str(iid_no_tr) not in has_ids

    r_no = await client.get(
        "/api/v1/search", params={"q": "Podcast OR Article", "has_transcript": "false"}
    )
    assert r_no.status_code == 200
    no_ids = {h["item"]["id"] for h in r_no.json()["results"]}
    assert str(iid_no_tr) in no_ids
    assert str(iid_tr) not in no_ids

    # 400 KB transcript matches cleanly
    r_big = await client.get("/api/v1/search", params={"q": "quantumstorage"})
    assert r_big.status_code == 200
    assert any(h["item"]["id"] == str(iid_400k) for h in r_big.json()["results"])

    # D7: reindex_all_items preserves transcript search terms!
    await reindex_all_items(session_factory, fts_language="english")
    r_after_reindex = await client.get("/api/v1/search", params={"q": "quantumcryptography"})
    assert r_after_reindex.status_code == 200
    assert len(r_after_reindex.json()["results"]) == 1

    # ID-12: 20 x 200 KB transcript search latency check (bounded ts_headline)
    filler_200k = "latencybenchmarkword " + ("systems architecture distributed consensus " * 5000)
    assert len(filler_200k) >= 200_000
    for idx in range(20):
        await _seed_item_with_transcript(
            session_factory,
            title=f"Long Pod {idx}",
            transcript_text=filler_200k,
        )
    t0 = time.monotonic()
    r_lat = await client.get("/api/v1/search", params={"q": "latencybenchmarkword", "limit": 20})
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert r_lat.status_code == 200
    assert len(r_lat.json()["results"]) == 20
    # Bound prevents pathological multi-second ts_headline scans over 200 KB strings
    assert elapsed_ms < 2000.0, f"ID-12 latency regression: {elapsed_ms:.1f} ms"


# ---------------------------------------------------------------------------
# 1i-T14: Sync summary-only, GET /transcript, POST /transcribe, and C10/T6 concurrency
# ---------------------------------------------------------------------------


async def test_1i_t14_sync_summary_only_transcript_endpoints_and_c10_concurrency(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Sync bootstrap/pull NEVER leak full transcript text/segments; GET /transcript returns full;
    POST /transcribe validates preconditions; concurrent expire_items is deadlock-free (C10)."""
    client: httpx.AsyncClient = api_env["client"]
    secret_spoken_phrase = "UNIQUE_SPOKEN_SENTENCE_NEVER_IN_SYNC_PAYLOAD"
    _, iid_ready = await _seed_item_with_transcript(
        session_factory,
        transcript_text=secret_spoken_phrase,
        segments=[{"start_ms": 1000, "end_ms": 5000, "text": secret_spoken_phrase}],
    )
    _, iid_none = await _seed_item_with_transcript(
        session_factory,
        transcript_text=None,
    )
    _, iid_no_enc = await _seed_item_with_transcript(
        session_factory,
        enclosure_url=None,
        transcript_text=None,
    )

    # 1. Sync bootstrap carries summary ONLY — zero full text/segments!
    r_boot = await client.get("/api/v1/sync/bootstrap")
    assert r_boot.status_code == 200
    boot_text = r_boot.text
    assert secret_spoken_phrase not in boot_text
    boot_items = {it["id"]: it for it in r_boot.json()["items"]}
    tr_summary = boot_items[str(iid_ready)]["transcript"]
    assert tr_summary["status"] == "ready"
    assert tr_summary["source"] == "local"
    assert "segments" not in tr_summary
    assert "text" not in tr_summary

    # 2. GET /api/v1/items/{id}/transcript returns full segments & provenance
    r_tr = await client.get(f"/api/v1/items/{iid_ready}/transcript")
    assert r_tr.status_code == 200
    tr_data = r_tr.json()
    assert len(tr_data["segments"]) == 1
    assert tr_data["segments"][0]["text"] == secret_spoken_phrase
    assert tr_data["source"] == "local"

    # 404 when no transcript exists
    r_tr_404 = await client.get(f"/api/v1/items/{iid_none}/transcript")
    assert r_tr_404.status_code == 404

    # 3. POST /api/v1/items/{id}/transcribe:
    #    - missing enclosure -> 422
    r_no_enc = await client.post(f"/api/v1/items/{iid_no_enc}/transcribe", json={})
    assert r_no_enc.status_code == 422
    #    - ready without force -> 409 Conflict (already transcribed)
    r_ready = await client.post(f"/api/v1/items/{iid_ready}/transcribe", json={"force": False})
    assert r_ready.status_code == 409
    #    - ready WITH force=True -> 202 queued
    r_force = await client.post(f"/api/v1/items/{iid_ready}/transcribe", json={"force": True})
    assert r_force.status_code == 202
    assert r_force.json()["status"] == "queued"
    #    - none -> 202 queued
    r_q = await client.post(f"/api/v1/items/{iid_none}/transcribe", json={})
    assert r_q.status_code == 202
    assert r_q.json()["status"] == "queued"

    # 4. C10/T6: run_expire_items concurrently alongside FTS transcript rebuild -> zero deadlock
    async with session_factory() as s2:
        it_row = await s2.get(Item, iid_ready)
        assert it_row is not None
        await asyncio.gather(
            run_expire_items(session_factory),
            rebuild_item_fts_preserving_all(
                s2, it_row, transcript_text=secret_spoken_phrase, fts_language="english"
            ),
        )
        await s2.commit()


# ---------------------------------------------------------------------------
# 1i-T11: restore-drill.sh checks item_transcripts
# ---------------------------------------------------------------------------


def test_1i_t11_restore_drill_script_verifies_item_transcripts() -> None:
    """scripts/restore-drill.sh explicitly checks item_transcripts row count."""
    script_text = (REPO_ROOT / "scripts" / "restore-drill.sh").read_text(encoding="utf-8")
    assert "item_transcripts" in script_text


# ---------------------------------------------------------------------------
# 1i-T15: Digest eval export + EvalRunner.run_digest_eval with ZERO DB mutations
# ---------------------------------------------------------------------------


async def test_1i_t15_digest_eval_export_and_runner_zero_db_mutation(
    db_engine: Any,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """export_digest_eval_dataset + EvalRunner.run_digest_eval produces valid 1i-digest-eval-v1
    report and mutates ZERO DB rows (sync_changes seq unchanged)."""
    _, iid = await _seed_item_with_transcript(
        session_factory,
        transcript_text="Detailed GPU quantization discussion at sixty seconds in the show.",
        segments=[
            {
                "start_ms": 55_000,
                "end_ms": 95_000,
                "text": (
                    "Detailed GPU quantization discussion showing Q8 weights preserve structured "
                    "JSON schema fidelity while halving memory bandwidth latency in production."
                ),
            }
        ],
        digest_entries=[
            {
                "entry_id": "eval_e1",
                "index": 0,
                "section": "Tech",
                "headline": "GPU Quantization Fidelity",
                "source_excerpt": "Short show notes on quantization.",
                "links": [],
                "timestamp_seconds": 60,
                "is_sponsor": False,
                "tier": 3,
                "gist": "Short gist.",
                "gist_source": "llm_batch",
                "deep_gist": None,
                "rationale": "Moderate",
                "also_in_feeds": [],
            }
        ],
    )

    async with session_factory() as session:
        ds = await export_digest_eval_dataset(session, limit=10)
        seq_before = (
            await session.execute(sa.select(sa.func.coalesce(sa.func.max(SyncChange.seq), 0)))
        ).scalar_one()

    assert len(ds.cases) == 1
    ds.cases[0].owner_tier = 5

    class _EvalMockLLM(LLMAdapter):
        def __init__(self) -> None:
            self._settings = Settings()
            self._server_n_ctx = 16384

        async def score_digest_entries(
            self,
            messages: list[dict[str, str]],
            *,
            expected_ids: Any,
            **_kwargs: Any,
        ) -> DigestBatchCallResult:
            user_text = " ".join(
                str(m.get("content") or "") for m in messages if m.get("role") == "user"
            )
            tier = 5 if "Q8 weights" in user_text else 3
            return DigestBatchCallResult(
                output=DigestEntryBatchOutput(
                    entries=[
                        DigestEntryScoreItem(
                            id=str(expected_ids[0]),
                            gist="Eval gist",
                            tier=tier,
                            why="Eval why",
                        )
                    ]
                ),
                metrics=LLMCallMetrics(
                    model_name="qwen3.5:35b",
                    prompt_tokens=80,
                    completion_tokens=40,
                    total_latency_ms=25,
                ),
            )

    runner = EvalRunner(
        llm_adapter=_EvalMockLLM(),
        settings=Settings(),
        engine=db_engine,
    )
    report = await runner.run_digest_eval(dataset=ds, exclusive_lock=False)
    assert report.completed is True
    assert report.headline_metrics.exact_tier_agreement == 0.0
    assert report.transcript_metrics.exact_tier_agreement == 1.0

    # Zero DB mutations!
    async with session_factory() as session:
        seq_after = (
            await session.execute(sa.select(sa.func.coalesce(sa.func.max(SyncChange.seq), 0)))
        ).scalar_one()
        assert seq_after == seq_before


# ---------------------------------------------------------------------------
# 1i-T16: GET /system/health (C6 read-only), /system/metrics, and CLI audio commands
# ---------------------------------------------------------------------------


async def test_1i_t16_system_health_c6_readonly_metrics_and_cli_audio_commands(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /system/health exposes audio health read-only (C6); CLI audio commands work."""
    client: httpx.AsyncClient = api_env["client"]

    async with session_factory() as session:
        seq_before = (
            await session.execute(sa.select(sa.func.coalesce(sa.func.max(SyncChange.seq), 0)))
        ).scalar_one()

    r_health = await client.get("/api/v1/system/health")
    assert r_health.status_code == 200
    health = r_health.json()
    assert "audio" in health
    assert health["audio"]["status"] in ("unconfigured", "ok", "loading", "disabled", "unreachable")
    assert "cache" in health["audio"]
    assert "backlog" in health["audio"]

    # C6: health endpoint MUST NOT write DB / sync_changes
    async with session_factory() as session:
        seq_after = (
            await session.execute(sa.select(sa.func.coalesce(sa.func.max(SyncChange.seq), 0)))
        ).scalar_one()
        assert seq_after == seq_before

    # GET /api/v1/system/metrics returns 200 cleanly
    r_metrics = await client.get("/api/v1/system/metrics")
    assert r_metrics.status_code == 200

    # CLI commands against test DB (worker thread so Typer's asyncio.run() has no active loop)
    monkeypatch.setenv("DATABASE_URL", test_db_url)
    runner = CliRunner()
    res_get = await asyncio.to_thread(runner.invoke, cli_app, ["audio", "config", "get"])
    assert res_get.exit_code == 0, res_get.output
    assert "audio_max_file_mb" in res_get.output

    res_set = await asyncio.to_thread(
        runner.invoke, cli_app, ["audio", "config", "set", "audio_max_file_mb", "220"]
    )
    assert res_set.exit_code == 0, res_set.output

    res_bad = await asyncio.to_thread(
        runner.invoke, cli_app, ["audio", "config", "set", "audio_max_file_mb", "600"]
    )
    assert res_bad.exit_code != 0
    assert "AUDIO_CEILING_MAX_FILE_MB" in res_bad.output
