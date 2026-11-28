"""Proven regression tests for Milestone 1d implementation review findings (H-01..H-08)."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import StubSafeHttpClient, make_rss_xml
from tests.integration.test_1d_enrichment_pipeline import (
    FakeLLMAdapter,
    _fake_call_result,
    make_test_item,
)

from smartrss.config import Settings
from smartrss.db.models import AppSettings, Feed, ItemEnrichment, ItemTag, Job, PromptConfig, Tag
from smartrss.db.sync_log import SyncEvent, sync_log
from smartrss.jobs.queue import claim_next_job, enqueue_job
from smartrss.llm.adapter import (
    EnrichmentCallResult,
    LLMClientError,
    LLMHealthStatus,
    LLMModelNotFoundError,
    LLMUnavailableError,
)
from smartrss.llm.prompts import (
    SYSTEM_PROMPT_MAX_TOKENS,
    PromptValidationError,
    validate_prompt_template,
)
from smartrss.search.fts import reindex_all_items
from smartrss.security.safe_http import FetchResult
from smartrss.worker import llm_slot as llm_slot_mod
from smartrss.worker.llm_slot import (
    LLMCircuitBreaker,
    execute_enrich_job_with_breaker,
    run_llm_daemon_loop,
    run_llm_once_slot,
)
from smartrss.worker.stages.poll_feed import run_poll_feed

# ---------------------------------------------------------------------------
# H-01: Half-open trial breaker, config-wide 400 across cycles, override probe & chat-only 500
# ---------------------------------------------------------------------------


async def test_h01_daemon_config_400_half_open_does_not_dead_letter_backlog(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H-01 (a): Across >=3 daemon breaker cycles with healthy /api/tags & identical 400,
    at most 1 item dead-letters, backoff escalates, and llm_unavailable_since stays stable.
    """
    monkeypatch.setattr(llm_slot_mod, "BREAKER_BACKOFF_SECONDS", (0, 0, 0, 0, 0, 0))

    feed_id = uuid.uuid4()
    items = [
        make_test_item(feed_id, guid=f"h01-{i}", url=f"https://h01.example.com/{i}", title=f"H {i}")
        for i in range(10)
    ]
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://h01.example.com/rss", title="H01"))
        await s.flush()
        s.add_all(items)
        await s.flush()
        for it in items:
            await enqueue_job(
                s,
                job_type="enrich_item",
                dedupe_key=f"item:{it.id}",
                item_id=it.id,
                feed_id=feed_id,
                priority=50,
            )
        await sync_log.record(
            s,
            [
                SyncEvent("feed", feed_id, "upsert"),
                *[SyncEvent("item", it.id, "upsert") for it in items],
            ],
        )
        await s.commit()

    probes = 0
    observed_since: list[datetime | None] = []

    class _Config400HealthyTagsAdapter(FakeLLMAdapter):
        async def check_llm_health(
            self, *, force: bool = False, extra_models: Any = ()
        ) -> LLMHealthStatus:
            nonlocal probes
            probes += 1
            async with session_factory() as chk:
                cfg = await chk.get(AppSettings, 1)
                observed_since.append(cfg.llm_unavailable_since if cfg else None)
            return self._health  # /api/tags stays "ok"!

    adapter = _Config400HealthyTagsAdapter(
        handler=lambda _m, _mod: LLMClientError(
            "bad format schema", status_code=400, error_body="unknown field: format"
        )
    )
    breaker = LLMCircuitBreaker()
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter,
            worker_id="daemon:h01:0",
            stop=stop,
            settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
            breaker=breaker,
            idle_poll_seconds=0.01,
        )
    )

    for _ in range(200):
        if probes >= 4 and breaker.consecutive_failures >= 4:
            break
        await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(task, timeout=5.0)

    assert probes >= 4
    assert breaker.consecutive_failures >= 4  # Backoff escalates instead of resetting to 1
    non_null_since = [ts for ts in observed_since if ts is not None]
    assert len(non_null_since) >= 3
    assert len(set(non_null_since)) == 1, (
        f"llm_unavailable_since reset across cycles: {non_null_since}"
    )

    async with session_factory() as s:
        dead = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(Job)
                .where(Job.job_type == "enrich_item", Job.status == "failed")
            )
        ).scalar_one()
        queued = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(Job)
                .where(Job.job_type == "enrich_item", Job.status == "queued")
            )
        ).scalar_one()
        assert dead <= 1, f"Expected <=1 dead-letter across >=4 breaker cycles, got {dead}"
        assert queued >= 9


async def test_h01_daemon_probes_model_override_and_chat_only_500_recovers_only_on_success(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H-01 (b) & (c): Daemon probes active model_override and keeps outage across chat-only 500."""
    monkeypatch.setattr(llm_slot_mod, "BREAKER_BACKOFF_SECONDS", (0, 0, 0, 0, 0, 0))

    feed_id = uuid.uuid4()
    item = make_test_item(feed_id, guid="h01-b", url="https://h01b.example.com/1", title="Override")
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://h01b.example.com/rss", title="H01b"))
        await s.flush()
        s.add(item)
        await s.flush()
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            item_id=item.id,
            feed_id=feed_id,
        )
        # Set active enrichment_system prompt model_override to a missing model
        await s.execute(
            sa.update(PromptConfig)
            .where(PromptConfig.name == "enrichment_system", PromptConfig.is_active.is_(True))
            .values(model_override="missing-override:7b")
        )
        await sync_log.record(
            s, [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item.id, "upsert")]
        )
        await s.commit()

    seen_extra_models: list[tuple[str, ...]] = []

    class _OverrideCheckingAdapter(FakeLLMAdapter):
        async def check_llm_health(
            self, *, force: bool = False, extra_models: Any = ()
        ) -> LLMHealthStatus:
            extras = tuple(extra_models)
            seen_extra_models.append(extras)
            if "missing-override:7b" in extras:
                return LLMHealthStatus(
                    configured=True,
                    runtime="ollama",
                    model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                    status="model_missing",
                    available_models_count=1,
                    checked_at=datetime.now(UTC),
                    error="Model 'missing-override:7b' not found",
                )
            return self._health

    adapter_ov = _OverrideCheckingAdapter(
        handler=lambda _m, _mod: LLMModelNotFoundError("404 missing-override:7b")
    )
    breaker_ov = LLMCircuitBreaker()
    stop_ov = asyncio.Event()
    t_ov = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter_ov,
            worker_id="daemon:ov:0",
            stop=stop_ov,
            settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
            breaker=breaker_ov,
            idle_poll_seconds=0.01,
        )
    )
    for _ in range(150):
        if len(seen_extra_models) >= 3:
            break
        await asyncio.sleep(0.02)
    stop_ov.set()
    await asyncio.wait_for(t_ov, timeout=5.0)

    # Probe saw the active override and prevented any further chat churn!
    assert len(seen_extra_models) >= 3
    assert all("missing-override:7b" in ex for ex in seen_extra_models)
    assert len(adapter_ov.calls) == 1
    assert breaker_ov.consecutive_failures >= 3

    # Now clear model_override and test chat-only 500 -> escalates without resetting
    # llm_unavailable_since, then clears llm_unavailable_since only after real enrichment succeeds!
    async with session_factory() as s:
        await s.execute(
            sa.update(PromptConfig)
            .where(PromptConfig.name == "enrichment_system", PromptConfig.is_active.is_(True))
            .values(model_override=None)
        )
        await s.commit()

    chat_attempts = 0
    since_during_500: list[datetime | None] = []

    class _Chat500ThenOkAdapter(FakeLLMAdapter):
        async def check_llm_health(
            self, *, force: bool = False, extra_models: Any = ()
        ) -> LLMHealthStatus:
            async with session_factory() as chk:
                cfg = await chk.get(AppSettings, 1)
                since_during_500.append(cfg.llm_unavailable_since if cfg else None)
            return self._health

    def _chat_handler(_m: Any, _mod: Any) -> EnrichmentCallResult:
        nonlocal chat_attempts
        chat_attempts += 1
        if chat_attempts <= 3:
            raise LLMUnavailableError("HTTP 500 chat backend error")
        return _fake_call_result()

    adapter_500 = _Chat500ThenOkAdapter(handler=_chat_handler)
    breaker_500 = LLMCircuitBreaker()
    stop_500 = asyncio.Event()
    t_500 = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter_500,
            worker_id="daemon:500:0",
            stop=stop_500,
            settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
            breaker=breaker_500,
            idle_poll_seconds=0.01,
        )
    )
    for _ in range(200):
        if chat_attempts >= 4 and not breaker_500.is_open and not breaker_500.half_open:
            break
        await asyncio.sleep(0.02)
    stop_500.set()
    await asyncio.wait_for(t_500, timeout=5.0)

    assert chat_attempts == 4
    assert len({ts for ts in since_during_500 if ts is not None}) == 1
    async with session_factory() as s:
        cfg_final = await s.get(AppSettings, 1)
        assert cfg_final is not None and cfg_final.llm_unavailable_since is None


# ---------------------------------------------------------------------------
# H-02: enrichment_user cap (422), system cap incl. suffix, & overflow Class 1
# ---------------------------------------------------------------------------


async def test_h02_prompt_caps_and_fixed_section_overflow_does_not_dead_letter(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """H-02: PUT enrichment_user >300 non-placeholder tokens -> 422; system+suffix >1200 -> 422;
    small server n_ctx / oversized fixed sections classify as Class 1 (0 dead-letters).
    """
    client: httpx.AsyncClient = api_env["client"]

    # 1. enrichment_user exceeding 300 non-placeholder tokens -> 422
    padded_user = "{{article_metadata}}\n{{article_content}}\n" + (
        "Extra non-placeholder guidance instructions. " * 120
    )
    r_u = await client.put(
        "/api/v1/prompts/enrichment_user",
        json={"template_text": padded_user, "expected_version": 1},
    )
    assert r_u.status_code == 422

    # 2. enrichment_system where template alone <= 1200 tokens, but template + suffix > 1200 -> 422
    near_cap_sys = "a" * int((SYSTEM_PROMPT_MAX_TOKENS - 15) * 3.5)
    with pytest.raises(PromptValidationError, match="safety suffix"):
        validate_prompt_template("enrichment_system", near_cap_sys)
    r_s = await client.put(
        "/api/v1/prompts/enrichment_system",
        json={"template_text": near_cap_sys, "expected_version": 1},
    )
    assert r_s.status_code == 422

    # 3. Fixed-section overflow (e.g. llama-server n_ctx=1024) -> Class 1, NEVER dead-letters!
    feed_id = uuid.uuid4()
    item = make_test_item(feed_id, guid="h02-1", url="https://h02.example.com/1", title="Overflow")
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://h02.example.com/rss", title="H02"))
        await s.flush()
        s.add(item)
        await s.flush()
        jid = await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            item_id=item.id,
            feed_id=feed_id,
        )
        await sync_log.record(
            s, [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item.id, "upsert")]
        )
        await s.commit()

    tiny_ctx_adapter = FakeLLMAdapter()
    tiny_ctx_adapter._server_n_ctx = 1024  # Simulates llama-server -c 4096 -np 4
    breaker = LLMCircuitBreaker()
    async with session_factory() as s:
        claimed = await claim_next_job(s, worker_id="w-h02", job_types=["enrich_item"])
        await s.commit()
    assert claimed is not None

    reason = await execute_enrich_job_with_breaker(
        session_factory,
        tiny_ctx_adapter,
        job=claimed,
        worker_id="w-h02",
        breaker=breaker,
    )
    assert reason == "config_overflow"
    assert breaker.is_open is True
    assert len(tiny_ctx_adapter.calls) == 0

    async with session_factory() as s:
        refreshed = await s.get(Job, jid)
        assert refreshed is not None
        assert refreshed.status == "queued"
        assert refreshed.attempts == 0


# ---------------------------------------------------------------------------
# H-03: Poll-time item update preserves current enrichment & tag FTS terms
# ---------------------------------------------------------------------------


async def test_h03_poll_update_preserves_enrichment_and_tag_fts_terms(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """H-03: Updating an enriched item during poll_feed preserves tldr/takeaways/tags in FTS."""
    client: httpx.AsyncClient = api_env["client"]
    feed_id = uuid.uuid4()
    item = make_test_item(
        feed_id,
        guid="h03-guid-1",
        url="https://h03.example.com/post-1",
        title="Initial Plain Title",
    )
    async with session_factory() as s:
        # Muted feed with fetch_full_text=False so poll updates entry without background re-enrich
        s.add(
            Feed(
                id=feed_id,
                feed_url="https://h03.example.com/rss",
                title="H03 Feed",
                status="muted",
                fetch_full_text=False,
            )
        )
        await s.flush()
        s.add(item)
        await s.flush()
        tag = Tag(slug="ziglang", display_name="Zig")
        s.add(tag)
        await s.flush()
        s.add(
            ItemEnrichment(
                item_id=item.id,
                model_name="qwen3.5",
                status="completed",
                tldr="Comptime reflection enables zero-overhead serialization.",
                takeaways=["Zig comptime evaluates types cleanly."],
                depth_type="deep-dive",
                relevance_tier=5,
                relevance_rationale="Systems match.",
                is_current=True,
            )
        )
        s.add(ItemTag(item_id=item.id, tag_id=tag.id))
        await s.flush()
        await sync_log.record(
            s, [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item.id, "upsert")]
        )
        await s.commit()

    await reindex_all_items(session_factory)
    r_before = await client.get("/api/v1/search", params={"q": "comptime"})
    assert r_before.status_code == 200 and len(r_before.json()["results"]) == 1

    # Poll updated RSS entry (title & summary changed -> entry_hash changed!)
    updated_rss = make_rss_xml(
        "H03 Feed",
        [
            {
                "title": "Revised Plain Title After Poll",
                "link": "https://h03.example.com/post-1",
                "guid": "h03-guid-1",
                "summary": "Updated summary without the enriched keywords.",
            }
        ],
    )
    http = StubSafeHttpClient(
        lambda u, _h: FetchResult(200, u, None, {}, updated_rss, "application/rss+xml")
    )
    out = await run_poll_feed(session_factory, http, feed_id=feed_id)
    assert out.items_updated == 1

    # Enriched tldr term and tag MUST still match in FTS!
    r_tldr = await client.get("/api/v1/search", params={"q": "comptime"})
    assert r_tldr.status_code == 200 and len(r_tldr.json()["results"]) == 1
    r_tag = await client.get("/api/v1/search", params={"q": "ziglang"})
    assert r_tag.status_code == 200 and len(r_tag.json()["results"]) == 1


# ---------------------------------------------------------------------------
# H-05: GET /api/v1/system/health ends DB tx before awaiting LLM probe
# ---------------------------------------------------------------------------


async def test_h05_system_health_closes_db_tx_before_llm_probe(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """H-05: No connection sits 'idle in transaction' while GET /api/v1/system/health probes LLM."""
    client: httpx.AsyncClient = api_env["client"]
    app = api_env["app"]
    observed_idle_in_tx: list[int] = []

    class _TxCheckingAdapter(FakeLLMAdapter):
        async def check_llm_health(
            self, *, force: bool = False, extra_models: Any = ()
        ) -> LLMHealthStatus:
            async with session_factory() as check_s:
                cnt = (
                    await check_s.execute(
                        sa.text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "AND state = 'idle in transaction' "
                            "AND pid <> pg_backend_pid()"
                        )
                    )
                ).scalar_one()
                observed_idle_in_tx.append(int(cnt))
            return self._health

    app.state.llm_adapter = _TxCheckingAdapter()
    r = await client.get("/api/v1/system/health")
    assert r.status_code == 200
    assert observed_idle_in_tx == [0], (
        f"DB tx remained open during LLM probe: {observed_idle_in_tx}"
    )


# ---------------------------------------------------------------------------
# H-07: Concurrent PUT /interest-profile and PUT /prompts/{name} return 200 + 409 (never 404)
# ---------------------------------------------------------------------------


async def test_h07_concurrent_interest_profile_and_prompt_updates_return_409_not_404(
    api_env: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """H-07: Under READ COMMITTED, concurrent PUTs serialize cleanly to {200, 409}, never 404.

    Holds a brief FOR UPDATE lock on the active row so both HTTP writers Deterministically overlap
    on the same active row; without advisory_xact_lock, READ COMMITTED re-eval returns 404.
    """
    from smartrss.db.models import InterestProfile

    client: httpx.AsyncClient = api_env["client"]
    # Warm up auth device last_seen_at so both concurrent PUTs reach the target table lock directly
    assert (await client.get("/api/v1/interest-profile")).status_code == 200

    async def _wait_for_two_lock_waiters() -> None:
        for _ in range(100):
            async with session_factory() as obs:
                waiters = (
                    await obs.execute(
                        sa.text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "AND wait_event_type = 'Lock'"
                        )
                    )
                ).scalar_one()
                if int(waiters) >= 2:
                    return
            await asyncio.sleep(0.01)

    # 1. Deterministic overlap on PUT /api/v1/interest-profile
    async with session_factory() as blocker:
        await blocker.execute(
            sa.select(InterestProfile.id)
            .where(InterestProfile.is_active.is_(True))
            .with_for_update()
        )
        t1 = asyncio.create_task(
            client.put(
                "/api/v1/interest-profile",
                json={"profile_markdown": "# Writer A", "expected_version": 1},
            )
        )
        t2 = asyncio.create_task(
            client.put(
                "/api/v1/interest-profile",
                json={"profile_markdown": "# Writer B", "expected_version": 1},
            )
        )
        await _wait_for_two_lock_waiters()
        await blocker.rollback()
    r1, r2 = await asyncio.gather(t1, t2)
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]
    loser_ip = r1 if r1.status_code == 409 else r2
    assert loser_ip.json()["detail"]["current_version"] == 2

    # 2. Deterministic overlap on PUT /api/v1/prompts/enrichment_system
    async with session_factory() as blocker:
        await blocker.execute(
            sa.select(PromptConfig.id)
            .where(PromptConfig.name == "enrichment_system", PromptConfig.is_active.is_(True))
            .with_for_update()
        )
        pt1 = asyncio.create_task(
            client.put(
                "/api/v1/prompts/enrichment_system",
                json={"template_text": "Prompt Writer A", "expected_version": 1},
            )
        )
        pt2 = asyncio.create_task(
            client.put(
                "/api/v1/prompts/enrichment_system",
                json={"template_text": "Prompt Writer B", "expected_version": 1},
            )
        )
        await _wait_for_two_lock_waiters()
        await blocker.rollback()
    p1, p2 = await asyncio.gather(pt1, pt2)
    assert sorted([p1.status_code, p2.status_code]) == [200, 409]
    loser_pr = p1 if p1.status_code == 409 else p2
    assert loser_pr.json()["detail"]["current_version"] == 2


# ---------------------------------------------------------------------------
# H-08: run_llm_once_slot cancellation release & daemon transient-error survival (L1, L2)
# ---------------------------------------------------------------------------


async def test_h08_run_once_llm_slot_cancel_and_daemon_transient_error(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H-08: Cancelling run_llm_once_slot restores job (attempts=0); daemon survives DB blip."""
    feed_id = uuid.uuid4()
    item = make_test_item(feed_id, guid="h08-1", url="https://h08.example.com/1", title="Cancel")
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://h08.example.com/rss", title="H08"))
        await s.flush()
        s.add(item)
        await s.flush()
        jid = await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item.id}",
            item_id=item.id,
            feed_id=feed_id,
        )
        await sync_log.record(
            s, [SyncEvent("feed", feed_id, "upsert"), SyncEvent("item", item.id, "upsert")]
        )
        await s.commit()

    # 1. Cancel run_llm_once_slot while LLM call is in flight -> released cleanly with attempts=0
    entered = asyncio.Event()

    async def _slow_llm(_m: Any, _mod: Any) -> EnrichmentCallResult:
        entered.set()
        await asyncio.sleep(10.0)
        return _fake_call_result()

    work_changed = asyncio.Event()
    io_done = asyncio.Event()
    io_done.set()
    once_task = asyncio.create_task(
        run_llm_once_slot(
            db_engine,
            session_factory,
            FakeLLMAdapter(_slow_llm),
            worker_id="once:h08:0",
            deadline=time.monotonic() + 30.0,
            work_changed=work_changed,
            io_done=io_done,
            settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=5.0)
    once_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await once_task

    async with session_factory() as s:
        refreshed = await s.get(Job, jid)
        assert refreshed is not None
        assert refreshed.status == "queued"
        assert refreshed.attempts == 0

    # 2. Daemon loop transient error in load_enrichment_gate -> loop survives & processes job (L1)
    real_load_gate = llm_slot_mod.load_enrichment_gate
    gate_calls = 0

    async def _flaky_load_gate(session: AsyncSession, **kwargs: Any) -> Any:
        nonlocal gate_calls
        gate_calls += 1
        if gate_calls == 1:
            raise RuntimeError("transient db blip")
        return await real_load_gate(session, **kwargs)

    monkeypatch.setattr(llm_slot_mod, "load_enrichment_gate", _flaky_load_gate)
    ok_adapter = FakeLLMAdapter()
    stop = asyncio.Event()
    d_task = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            ok_adapter,
            worker_id="daemon:h08:0",
            stop=stop,
            settings=Settings(LLM_BASE_URL="http://127.0.0.1:11434"),
            idle_poll_seconds=0.02,
        )
    )
    for _ in range(100):
        if len(ok_adapter.calls) >= 1:
            break
        await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(d_task, timeout=5.0)

    assert gate_calls >= 2
    assert len(ok_adapter.calls) == 1
