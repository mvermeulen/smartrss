"""Real-PostgreSQL integration tests for Milestone 1d CLI, sync, FTS & REST APIs (T11..T13)."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import StubSafeHttpClient, make_rss_xml
from tests.integration.test_1d_enrichment_pipeline import FakeLLMAdapter, make_test_item
from typer.testing import CliRunner

from smartrss.cli import app as cli_app
from smartrss.config import Settings
from smartrss.db.models import AppSettings, Feed, ItemEnrichment, ItemTag, Job, Tag
from smartrss.db.sync_log import APP_SETTINGS_ENTITY_ID, SyncEvent, sync_log
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.jobs.queue import enqueue_job
from smartrss.llm.adapter import LLMHealthStatus
from smartrss.search.fts import reindex_all_items
from smartrss.security.safe_http import FetchResult
from smartrss.worker.runner import run_worker_once
from smartrss.worker.stages.enrich_item import backfill_unenriched_items
from smartrss.worker.stages.extract_content import _set_extraction_status


async def test_1d_t11_run_once_enrich_and_cli_commands(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run-once --stage enrich updates pipeline_runs.items_enriched/total_llm_ms + CLI commands."""
    feed_id = uuid.uuid4()
    item = make_test_item(
        feed_id,
        guid="t11-1",
        url="https://t11.example.com/1",
        title="Enrich Stage Test",
        extracted_text="Full extracted article text.",
    )
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://t11.example.com/rss", title="T11"))
        await s.flush()
        s.add(item)
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item.id, "upsert")]
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            item_id=item.id,
            feed_id=feed_id,
        )
        await s.commit()

    adapter = FakeLLMAdapter()
    stub_http = StubSafeHttpClient(lambda u, _h: FetchResult(200, u, None, {}, b"", "text/plain"))
    summary = await run_worker_once(
        db_engine,
        session_factory,
        stub_http,
        stage="enrich",
        llm_adapter=adapter,
        settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
    )
    assert summary.status == "completed"
    assert summary.exit_code == 0
    assert summary.items_enriched == 1
    assert summary.total_llm_ms > 0

    from smartrss.config import get_settings

    monkeypatch.setenv("DATABASE_URL", test_db_url)
    monkeypatch.setenv("LLM_BASE_URL", "")
    get_settings.cache_clear()
    runner = CliRunner()

    r_health = await asyncio.to_thread(runner.invoke, cli_app, ["llm", "health"])
    assert r_health.exit_code == 1
    assert "status=unconfigured" in r_health.stdout

    r_set1 = await asyncio.to_thread(
        runner.invoke, cli_app, ["settings", "set", "llm_paused", "true"]
    )
    assert r_set1.exit_code == 0
    assert "llm_paused=True" in r_set1.stdout

    r_set2 = await asyncio.to_thread(
        runner.invoke, cli_app, ["settings", "set", "enrichment_timezone", "America/Denver"]
    )
    assert r_set2.exit_code == 0
    assert "enrichment_timezone=America/Denver" in r_set2.stdout

    r_get = await asyncio.to_thread(runner.invoke, cli_app, ["settings", "get"])
    assert r_get.exit_code == 0
    got = json.loads(r_get.stdout)
    assert got["llm_paused"] is True
    assert got["enrichment_timezone"] == "America/Denver"


async def test_1d_t11b_gated_run_once_stage_all_completes_quickly(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """W-04: run-once --stage all drains poll+extract <5s under unconfigured/paused/slot busy."""
    rss = make_rss_xml(
        "Gated Feed",
        [{"title": "Gated Article", "link": "https://t11b.example.com/1", "guid": "g1"}],
    )
    html = (
        b"<html><head><title>Gated Article</title></head><body><article><h1>Gated Article</h1>"
        b"<p>PostgreSQL MVCC allows concurrent readers and writers to operate without blocking "
        b"each other by preserving row versions identified by transaction IDs.</p>"
        b"<p>Local-first RSS readers replicate curated metadata into IndexedDB over home Wi-Fi "
        b"using monotonic watermarks so laptops can browse comfortably while detached.</p>"
        b"<p>Decoupling raw ingestion from asynchronous LLM enrichment ensures that new feed "
        b"entries appear immediately even while the inference server is offline.</p>"
        b"</article></body></html>"
    )
    http = StubSafeHttpClient(
        lambda u, _h: (
            FetchResult(200, u, None, {}, rss, "application/rss+xml")
            if u.endswith("/rss")
            else FetchResult(200, u, None, {}, html, "text/html")
        )
    )

    for mode in ("unconfigured", "paused", "slot_busy"):
        feed_id = uuid.uuid4()
        async with session_factory() as s:
            s.add(
                Feed(
                    id=feed_id,
                    feed_url=f"https://t11b-{mode}.example.com/rss",
                    title=f"Gated {mode}",
                    next_fetch_at=datetime.now(UTC) - timedelta(minutes=5),
                )
            )
            await s.flush()
            cfg = await s.get(AppSettings, 1)
            assert cfg is not None
            cfg.llm_paused = mode == "paused"
            await s.flush()
            await sync_log.record(
                s,
                [
                    SyncEvent("feed", feed_id, "upsert"),
                    SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert"),
                ],
            )
            await s.commit()

        cfg_obj = Settings(LLM_BASE_URL="" if mode == "unconfigured" else "http://127.0.0.1:11434")
        t0 = time.monotonic()
        if mode == "slot_busy":
            async with advisory_session_lock(db_engine, LOCK_LLM_SLOT) as held:
                assert held is True
                summary = await run_worker_once(
                    db_engine,
                    session_factory,
                    http,
                    stage="all",
                    feed_id=feed_id,
                    llm_adapter=FakeLLMAdapter(),
                    settings=cfg_obj,
                )
        else:
            summary = await run_worker_once(
                db_engine,
                session_factory,
                http,
                stage="all",
                feed_id=feed_id,
                llm_adapter=FakeLLMAdapter(configured=(mode != "unconfigured")),
                settings=cfg_obj,
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0, f"Gated run-once ({mode}) took {elapsed:.2f}s"
        assert summary.status == "partial"
        assert summary.items_polled == 1
        assert summary.items_extracted == 1
        assert summary.jobs_deferred >= 1
        assert summary.notes is not None
        expected_note = (
            "llm_unconfigured"
            if mode == "unconfigured"
            else "llm_paused"
            if mode == "paused"
            else "llm_slot_busy"
        )
        assert expected_note in summary.notes


async def test_1d_t11c_llm_backfill_eligibility_and_idempotency(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """W-05 & Q-5: Backfill enqueues only eligible unenriched items and is idempotent on 2nd run."""
    active_f = uuid.uuid4()
    muted_f = uuid.uuid4()
    async with session_factory() as s:
        s.add_all(
            [
                Feed(id=active_f, feed_url="https://bf.example.com/a", title="Active"),
                Feed(
                    id=muted_f, feed_url="https://bf.example.com/m", title="Muted", status="muted"
                ),
            ]
        )
        await s.flush()
        e1 = make_test_item(
            active_f, guid="e1", url="https://bf.example.com/e1", extraction_status="ok"
        )
        e2 = make_test_item(
            active_f, guid="e2", url="https://bf.example.com/e2", extraction_status="fallback_rss"
        )
        e3 = make_test_item(
            active_f, guid="e3", url="https://bf.example.com/e3", extraction_status="failed"
        )
        p1 = make_test_item(
            active_f, guid="p1", url="https://bf.example.com/p1", extraction_status="pending"
        )
        m1 = make_test_item(
            muted_f, guid="m1", url="https://bf.example.com/m1", extraction_status="ok"
        )
        x1 = make_test_item(
            active_f,
            guid="x1",
            url="https://bf.example.com/x1",
            extraction_status="ok",
            state="expired",
        )
        d1 = make_test_item(
            active_f, guid="d1", url="https://bf.example.com/d1", extraction_status="ok"
        )
        items = [e1, e2, e3, p1, m1, x1, d1]
        s.add_all(items)
        await s.flush()
        s.add(
            ItemEnrichment(item_id=d1.id, model_name="qwen3.5", status="completed", is_current=True)
        )
        await s.flush()
        await sync_log.record(
            s,
            [
                SyncEvent("feed", active_f, "upsert"),
                SyncEvent("feed", muted_f, "upsert"),
                *[SyncEvent("item", it.id, "upsert") for it in items],
            ],
        )
        await s.commit()

    r1 = await backfill_unenriched_items(session_factory, state="unread")
    assert r1.enqueued_count == 3
    assert r1.already_active_count == 0

    async with session_factory() as s:
        jobs = (
            (await s.execute(sa.select(Job).where(Job.job_type == "enrich_item"))).scalars().all()
        )
        assert {j.item_id for j in jobs} == {e1.id, e2.id, e3.id}
        assert all(j.priority == 90 and j.payload.get("is_backfill") is True for j in jobs)

    r2 = await backfill_unenriched_items(session_factory, state="unread")
    assert r2.enqueued_count == 0
    assert r2.already_active_count == 3


async def test_1d_t12_sync_hydration_and_enriched_fts_search(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Sync bootstrap/pull hydrates enrichment/tags/profile/settings; FTS filters & preserves."""
    client: httpx.AsyncClient = api_env["client"]
    r_feed = await client.post("/api/v1/feeds", json={"feed_url": "https://t12.example.com/rss"})
    feed_id = uuid.UUID(r_feed.json()["id"])

    item_ok = make_test_item(
        feed_id, guid="t12-ok", url="https://t12.example.com/ok", title="Generic Title One"
    )
    item_fail = make_test_item(
        feed_id, guid="t12-fail", url="https://t12.example.com/fail", title="Generic Title Two"
    )
    async with session_factory() as s:
        s.add_all([item_ok, item_fail])
        await s.flush()
        t_pg = Tag(slug="pgvector", display_name="pgvector")
        s.add(t_pg)
        await s.flush()
        s.add_all(
            [
                ItemEnrichment(
                    item_id=item_ok.id,
                    model_name="qwen3.5",
                    status="completed",
                    tldr="Vector similarity search with HNSW indexes.",
                    takeaways=["HNSW accelerates approximate nearest neighbors."],
                    depth_type="deep-dive",
                    relevance_tier=5,
                    relevance_rationale="Core database topic.",
                    is_current=True,
                ),
                ItemTag(item_id=item_ok.id, tag_id=t_pg.id),
                ItemEnrichment(
                    item_id=item_fail.id,
                    model_name="qwen3.5",
                    status="failed",
                    error_message="EnrichmentParseError: invalid json",
                    is_current=True,
                ),
            ]
        )
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("item", item_ok.id, "upsert"), SyncEvent("item", item_fail.id, "upsert")]
        )
        await s.commit()

    reindexed = await reindex_all_items(session_factory)
    assert reindexed == 2

    boot = await client.get("/api/v1/sync/bootstrap")
    assert boot.status_code == 200
    body = boot.json()
    assert body["interest_profile"]["version"] == 1
    assert body["app_settings"]["llm_paused"] is False
    assert body["app_settings"]["enrichment_schedule_mode"] == "continuous"
    by_id = {it["id"]: it for it in body["items"]}
    assert by_id[str(item_ok.id)]["enrichment"]["tldr"].startswith("Vector similarity")
    assert by_id[str(item_ok.id)]["tags"] == ["pgvector"]
    assert by_id[str(item_fail.id)]["enrichment"]["status"] == "failed"
    assert "EnrichmentParseError" in by_id[str(item_fail.id)]["enrichment"]["error_summary"]

    r_q = await client.get(
        "/api/v1/search",
        params={"q": "HNSW", "tag": "pgvector", "depth": "deep-dive", "min_tier": 4},
    )
    assert r_q.status_code == 200
    hits = r_q.json()["results"]
    assert len(hits) == 1 and hits[0]["item"]["id"] == str(item_ok.id)
    assert hits[0]["item"]["tags"] == ["pgvector"]
    assert hits[0]["item"]["enrichment"]["relevance_tier"] == 5

    async with session_factory() as s:
        await _set_extraction_status(
            s,
            item_id=item_ok.id,
            extraction_status="ok",
            extracted_text="Freshly re-extracted body.",
        )
        await s.commit()
    r_q2 = await client.get("/api/v1/search", params={"q": "HNSW"})
    assert r_q2.status_code == 200 and len(r_q2.json()["results"]) == 1


async def test_1d_t13_management_rest_apis_and_pause_unload(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """All 1d REST APIs, 409 conflicts, 422 caps, model_override warning, unload & metrics."""
    client: httpx.AsyncClient = api_env["client"]
    app = api_env["app"]

    fake_adapter = FakeLLMAdapter(
        health=LLMHealthStatus(
            configured=True,
            runtime="ollama",
            model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
            status="ok",
            available_models_count=1,
            checked_at=datetime.now(UTC),
            available_models=["qwen3.5:35b-a3b-q8_0-ctx256k"],
            error=None,
        )
    )
    app.state.llm_adapter = fake_adapter

    # 1. Interest Profile GET / PUT + 409 conflict
    r_ip = await client.get("/api/v1/interest-profile")
    assert r_ip.status_code == 200
    assert r_ip.json()["version"] == 1
    assert r_ip.json()["budget_tokens"] == 800

    r_ip_ok = await client.put(
        "/api/v1/interest-profile",
        json={"profile_markdown": "# Updated Profile\n- Systems", "expected_version": 1},
    )
    assert r_ip_ok.status_code == 200
    assert r_ip_ok.json()["version"] == 2

    r_ip_409 = await client.put(
        "/api/v1/interest-profile",
        json={"profile_markdown": "# Stale", "expected_version": 1},
    )
    assert r_ip_409.status_code == 409
    assert r_ip_409.json()["detail"]["current_version"] == 2

    # 2. Prompts GET / PUT / versions / reset-default / validation / model_override warning (W-18)
    r_pr = await client.get("/api/v1/prompts")
    assert r_pr.status_code == 200
    by_name = {p["name"]: p for p in r_pr.json()}
    assert by_name["enrichment_system"]["version"] == 1

    r_bad_usr = await client.put(
        "/api/v1/prompts/enrichment_user",
        json={"template_text": "No content placeholder", "expected_version": 1},
    )
    assert r_bad_usr.status_code == 422

    # Non-null model_override on PUT /prompts/{name} is rejected with 422 (1k-D02)
    r_ov_422 = await client.put(
        "/api/v1/prompts/enrichment_system",
        json={
            "template_text": "Concise technical curator.",
            "model_override": "custom-model:latest",
            "expected_version": 1,
        },
    )
    assert r_ov_422.status_code == 422

    r_upd_sys = await client.put(
        "/api/v1/prompts/enrichment_system",
        json={
            "template_text": "Concise technical curator.",
            "model_override": None,
            "expected_version": 1,
        },
    )
    assert r_upd_sys.status_code == 200
    assert r_upd_sys.json()["version"] == 2
    assert r_upd_sys.json()["origin"] == "user"
    assert r_upd_sys.json()["warnings"] == []

    r_pr_409 = await client.put(
        "/api/v1/prompts/enrichment_system",
        json={"template_text": "Stale", "expected_version": 1},
    )
    assert r_pr_409.status_code == 409

    r_vers = await client.get("/api/v1/prompts/enrichment_system/versions")
    assert r_vers.status_code == 200 and len(r_vers.json()) == 2

    r_reset = await client.post("/api/v1/prompts/enrichment_system/reset-default")
    assert r_reset.status_code == 200
    assert r_reset.json()["origin"] == "default"
    assert r_reset.json()["version"] == 1

    # 3. Re-enrich item & feed unread
    r_feed = await client.post("/api/v1/feeds", json={"feed_url": "https://t13.example.com/rss"})
    feed_id = uuid.UUID(r_feed.json()["id"])
    item = make_test_item(
        feed_id, guid="t13-1", url="https://t13.example.com/1", title="Re-enrich Item"
    )
    async with session_factory() as s:
        s.add(item)
        await s.flush()
        await sync_log.record(s, [SyncEvent("item", item.id, "upsert")])
        await s.commit()

    r_ri = await client.post(f"/api/v1/items/{item.id}/re-enrich")
    assert r_ri.status_code == 200 and r_ri.json()["queued"] is True

    r_rf = await client.post(f"/api/v1/feeds/{feed_id}/re-enrich-unread")
    assert r_rf.status_code == 200 and r_rf.json()["already_active_count"] == 1

    # 4. PATCH /settings validation + FALSE->TRUE pause unload (Q-7) & TRUE->TRUE no re-unload
    r_bad_tz = await client.patch("/api/v1/settings", json={"enrichment_timezone": "Bad/Zone"})
    assert r_bad_tz.status_code == 422

    r_bad_cron = await client.patch(
        "/api/v1/settings", json={"enrichment_cron_expression": "invalid"}
    )
    assert r_bad_cron.status_code == 422

    r_pause = await client.patch("/api/v1/settings", json={"llm_paused": True})
    assert r_pause.status_code == 200
    assert r_pause.json()["llm_paused"] is True
    assert len(fake_adapter.unload_calls) == 1

    r_pause_again = await client.patch("/api/v1/settings", json={"llm_paused": True})
    assert r_pause_again.status_code == 200
    assert len(fake_adapter.unload_calls) == 1

    async def _fail_unload(_models: Any) -> Any:
        raise RuntimeError("ollama offline")

    fake_adapter.unload_models = _fail_unload  # type: ignore[method-assign]
    await client.patch("/api/v1/settings", json={"llm_paused": False})
    r_pause_down = await client.patch("/api/v1/settings", json={"llm_paused": True})
    assert r_pause_down.status_code == 200

    # 5. /api/v1/system/health & /api/v1/system/metrics
    r_sys = await client.get("/api/v1/system/health")
    assert r_sys.status_code == 200
    assert r_sys.json()["llm"]["status"] == "ok"

    r_met = await client.get("/api/v1/system/metrics?window=24h")
    assert r_met.status_code == 200
    assert "readiness_lag" in r_met.json()
    assert "llm_breakdown" in r_met.json()
