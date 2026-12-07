"""Real-PostgreSQL E2E fixture & verification helper for Milestone 1c Playwright tests."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from smartrss.db.engine import build_engine, build_sessionmaker
from smartrss.db.models import (
    Category,
    Cluster,
    ClusterExclusion,
    Device,
    Feed,
    FeedbackEvent,
    InterestProfile,
    Item,
    ItemEnrichment,
    ItemTag,
    ItemTranscript,
    Job,
    ModelAbTrial,
    PipelineRun,
    ResearchSource,
    StageMetric,
    SyncMutation,
    Tag,
)
from smartrss.db.sync_log import (
    INTEREST_PROFILE_ENTITY_ID,
    SyncEvent,
    bypass_sync_guard,
    execute_synced,
    sync_log,
)
from smartrss.search.fts import reindex_all_items
from smartrss.security.auth import create_pairing_code

DEFAULT_TEST_DB_URL = (
    "postgresql+psycopg://smartrss_test:smartrss_test@127.0.0.1:5433/smartrss_test"
)


def get_db_url() -> str:
    return os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DB_URL)


def ensure_migrated(db_url: str) -> None:
    backend_dir = Path(__file__).resolve().parents[4] / "backend"
    cfg = AlembicConfig(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_command.upgrade(cfg, "head")


async def cmd_reset_and_seed(args: argparse.Namespace) -> dict[str, Any]:
    db_url = get_db_url()
    ensure_migrated(db_url)
    engine = build_engine(db_url, strict_sync_guard=True)
    factory = build_sessionmaker(engine, strict_sync_guard=True)
    try:
        with bypass_sync_guard():
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "TRUNCATE TABLE model_comparison_votes, model_ab_trials, llm_config_audit, stage_metrics, jobs, pipeline_runs, sync_mutations, "
                        "feedback_events, research_sources, item_transcripts, audio_assets, "
                        "item_embeddings, cluster_exclusions, "
                        "item_enrichments, item_tags, tags, items, clusters, feeds, categories, "
                        "sync_changes, pairing_codes, devices RESTART IDENTITY CASCADE"
                    )
                )
                await conn.execute(sa.text("DELETE FROM interest_profiles WHERE version > 1"))
                await conn.execute(
                    sa.text("UPDATE interest_profiles SET is_active = TRUE WHERE version = 1")
                )
                await conn.execute(
                    sa.text(
                        "DELETE FROM prompt_configs WHERE NOT ("
                        "origin = 'default' AND default_revision = '1d-v1')"
                    )
                )
                await conn.execute(
                    sa.text(
                        "UPDATE prompt_configs SET is_active = TRUE "
                        "WHERE origin = 'default' AND default_revision = '1d-v1'"
                    )
                )
                await conn.execute(
                    sa.text(
                        "UPDATE sync_state SET current_seq = 0, pruned_through_seq = 0, "
                        "instance_epoch = gen_random_uuid(), updated_at = now() WHERE id = 1"
                    )
                )
                await conn.execute(
                    sa.text(
                        "UPDATE app_settings SET default_expiration_days = 30, backfill_cap = 10, "
                        "default_poll_interval_minutes = 60, last_retention_cleanup_at = NULL, "
                        "llm_paused = FALSE, llm_quiet_hours_enabled = FALSE, "
                        "llm_chat_model = NULL, llm_num_ctx = NULL, "
                        "llm_quiet_hours_start = 9, llm_quiet_hours_end = 17, "
                        "enrichment_schedule_mode = 'continuous', "
                        "enrichment_cron_expression = '0 */2 * * *', "
                        "enrichment_window_minutes = 60, enrichment_timezone = 'UTC', "
                        "llm_unavailable_since = NULL, llm_last_error = NULL, "
                        "clustering_enabled = TRUE, cluster_window_hours = 72, "
                        "cluster_max_span_hours = 168, cluster_borderline_llm_enabled = TRUE, "
                        "cluster_model_thresholds = '{}'::jsonb, "
                        "embed_unavailable_since = NULL, embed_last_error = NULL, "
                        "research_enabled = TRUE, research_auto_heuristic_enabled = FALSE, "
                        "research_max_sources_per_item = 2, research_max_pdf_mb = 20, "
                        "research_max_html_mb = 5, research_max_pdf_pages = 50, "
                        "research_max_hops_cap = 1, research_timeout_seconds = 30, "
                        "calibration_enabled = TRUE, calibration_max_examples = 6, "
                        "digest_highlight_tier = 4, "
                        "digest_coverage_model_thresholds = '{}'::jsonb, "
                        "audio_enabled = TRUE, audio_retention_days = 14, "
                        "audio_cache_max_gb = 20, audio_free_space_floor_gb = 5, "
                        "audio_max_file_mb = 300, audio_max_duration_minutes = 240, "
                        "audio_download_stall_seconds = 30, audio_download_wall_seconds = 600, "
                        "audio_transcribe_wall_seconds = 900, audio_vad_enabled = TRUE, "
                        "audio_default_language = 'en', "
                        'audio_analytics_prefixes = \'["chtbl.com/track/", "pdst.fm/e/", '
                        '"dts.podtrac.com/redirect.mp3/", "dts.podtrac.com/redirect.m4a/", '
                        '"pscrb.fm/rss/p/", "op3.dev/e/", "chrt.fm/track/", '
                        '"claritaspod.com/measure/", "tracking.swap.fm/track/"]\'::jsonb, '
                        "audio_prefer_publisher_transcript = TRUE, "
                        "audio_publisher_transcript_min_words = 200, "
                        "audio_transcript_window_pad_seconds = 10, "
                        "audio_transcript_window_max_words = 900, "
                        "audio_transcript_max_segments = 5000, "
                        "audio_transcript_max_chars = 400000, "
                        "digest_transcript_tiers = FALSE, "
                        "transcriber_unavailable_since = NULL, transcriber_last_error = NULL, "
                        "updated_at = now() WHERE id = 1"
                    )
                )

        now = datetime.now(UTC)
        out: dict[str, Any] = {
            "category_ids": {},
            "feed_ids": {},
            "item_ids": [],
            "cluster_ids": [],
            "dead_letter_job_ids": [],
        }

        async with factory() as session:
            cat_tech = Category(id=uuid.uuid4(), name="Tech", sort_order=0)
            cat_science = Category(id=uuid.uuid4(), name="Science", sort_order=1)
            cat_temp = Category(id=uuid.uuid4(), name="TempCategory", sort_order=2)
            session.add_all([cat_tech, cat_science, cat_temp])
            await session.flush()

            feed_alpha = Feed(
                id=uuid.uuid4(),
                category_id=cat_tech.id,
                feed_url="https://alpha.example.com/rss.xml",
                site_url="https://alpha.example.com",
                title="Alpha Engineering",
                status="active",
                health_state="healthy",
                poll_interval_minutes=60,
                last_fetched_at=now - timedelta(minutes=10),
                last_success_at=now - timedelta(minutes=10),
                curation_instructions="Focus on distributed systems.",
                config_version=1,
            )
            feed_beta = Feed(
                id=uuid.uuid4(),
                category_id=cat_science.id,
                feed_url="https://beta.example.com/feed.xml",
                site_url="https://beta.example.com",
                title="Beta Science",
                status="active",
                health_state="degraded" if args.health_fixtures else "healthy",
                consecutive_errors=3 if args.health_fixtures else 0,
                last_error="HTTP 503 Upstream Timeout" if args.health_fixtures else None,
                poll_interval_minutes=60,
                last_fetched_at=now - timedelta(minutes=25),
                last_success_at=now - timedelta(hours=4),
                curation_instructions="",
                config_version=1,
            )
            feeds_to_add = [feed_alpha, feed_beta]
            feed_broken: Feed | None = None
            if args.health_fixtures:
                feed_broken = Feed(
                    id=uuid.uuid4(),
                    category_id=cat_tech.id,
                    feed_url="https://broken.example.com/atom.xml",
                    site_url="https://broken.example.com",
                    title="Broken Wire",
                    status="active",
                    health_state="broken",
                    consecutive_errors=8,
                    last_error="DNS lookup failed for broken.example.com",
                    poll_interval_minutes=60,
                    last_fetched_at=now - timedelta(minutes=5),
                    last_success_at=now - timedelta(days=3),
                    curation_instructions="",
                    config_version=1,
                )
                feeds_to_add.append(feed_broken)

            session.add_all(feeds_to_add)
            await session.flush()

            events: list[SyncEvent] = [
                SyncEvent("category", cat_tech.id, "upsert"),
                SyncEvent("category", cat_science.id, "upsert"),
                SyncEvent("category", cat_temp.id, "upsert"),
                SyncEvent("feed", feed_alpha.id, "upsert"),
                SyncEvent("feed", feed_beta.id, "upsert"),
            ]
            if feed_broken is not None:
                events.append(SyncEvent("feed", feed_broken.id, "upsert"))

            items_to_add: list[Item] = []

            if args.hostile:
                hostile_html = (
                    "<p>Hostile article body</p>"
                    '<script>window.__xssExecuted = "script";</script>'
                    '<img src="https://blocked.invalid/pixel.gif" alt="Blocked Diagram" '
                    "onerror=\"window.__xssExecuted = 'img'\">"
                    '<svg onload="window.__xssExecuted = \'svg\'"><circle r="5"/></svg>'
                    "<math><mtext><table><mglyph><style><!--</style>"
                    "<img title=\"--&gt;&lt;img src=1 onerror=window.__xssExecuted='mxss'&gt;\">"
                    "</mglyph></table></mtext></math>"
                    "<a href=\"javascript:window.__xssExecuted='js'\">Evil JS Link</a> "
                    '<a href="/2026/11/safe-relative">Safe Relative Link</a>'
                )
                hostile_item = Item(
                    id=uuid.uuid4(),
                    feed_id=feed_alpha.id,
                    guid="hostile-guid-1",
                    raw_url="https://alpha.example.com/2026/11/hostile",
                    canonical_url="https://alpha.example.com/2026/11/hostile",
                    title="Hostile <script>alert(1)</script> Security Probe",
                    author="Mallory",
                    published_at=now - timedelta(minutes=1),
                    fetched_at=now - timedelta(minutes=1),
                    raw_summary=hostile_html,
                    extracted_text="Safe plain extracted text with <script>ignored()</script>.",
                    extraction_status="ok",
                    state="unread",
                    is_starred=False,
                    read_state_updated_at=now - timedelta(minutes=1),
                    starred_updated_at=now - timedelta(minutes=1),
                )
                items_to_add.append(hostile_item)

            count = max(0, int(args.items))
            for idx in range(count):
                target_feed = feed_alpha if idx % 2 == 0 else feed_beta
                ts = now - timedelta(minutes=idx + 2)
                topic = "PostgreSQL" if idx % 3 == 0 else "Distributed"
                summary_topic = (
                    "SQLite and PostgreSQL sync" if idx == 0 else "offline-first caching"
                )
                item = Item(
                    id=uuid.uuid4(),
                    feed_id=target_feed.id,
                    guid=f"item-guid-{idx}",
                    raw_url=f"https://example.com/articles/{idx}",
                    canonical_url=f"https://example.com/articles/{idx}",
                    title=f"Article {idx:03d}: {topic} Systems Note",
                    author="Alice" if idx % 2 == 0 else "Bob",
                    published_at=ts,
                    fetched_at=ts,
                    raw_summary=(
                        f"<p>Summary paragraph for article {idx} discussing {summary_topic}.</p>"
                    ),
                    extracted_text=f"Full extracted text for article {idx}.",
                    extraction_status="ok",
                    state="unread",
                    is_starred=(idx == 1),
                    starred_at=(ts if idx == 1 else None),
                    read_state_updated_at=ts,
                    starred_updated_at=ts,
                )
                items_to_add.append(item)

            if args.include_expired:
                exp_ts = now - timedelta(days=45)
                expired_item = Item(
                    id=uuid.uuid4(),
                    feed_id=feed_alpha.id,
                    guid="expired-archive-guid",
                    raw_url="https://alpha.example.com/archive/old-post",
                    canonical_url="https://alpha.example.com/archive/old-post",
                    title="Archived Quantum Consensus Deep Dive",
                    author="Archive Author",
                    published_at=exp_ts,
                    fetched_at=exp_ts,
                    raw_summary="<p>Historical archived article from 45 days ago.</p>",
                    extracted_text="Historical quantum consensus archived text.",
                    extraction_status="ok",
                    state="expired",
                    is_starred=False,
                    expired_at=now - timedelta(days=15),
                    read_state_updated_at=exp_ts,
                    starred_updated_at=exp_ts,
                )
                items_to_add.append(expired_item)

            session.add_all(items_to_add)
            await session.flush()

            if getattr(args, "enriched_fixtures", False) and len(items_to_add) >= 2:
                tag_pg = Tag(slug="postgresql", display_name="PostgreSQL")
                tag_sys = Tag(slug="systems", display_name="Systems")
                session.add_all([tag_pg, tag_sys])
                await session.flush()

                session.add(
                    ItemEnrichment(
                        item_id=items_to_add[0].id,
                        model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                        status="completed",
                        tldr="Deep dive into PostgreSQL MVCC visibility maps and vacuum.",
                        takeaways=[
                            "Visibility maps enable index-only scans.",
                            "VACUUM freezes old transaction IDs to prevent wraparound.",
                        ],
                        depth_type="deep-dive",
                        relevance_tier=5,
                        relevance_rationale="Directly aligned with database systems priorities.",
                        is_current=True,
                    )
                )
                session.add_all(
                    [
                        ItemTag(item_id=items_to_add[0].id, tag_id=tag_pg.id),
                        ItemTag(item_id=items_to_add[0].id, tag_id=tag_sys.id),
                    ]
                )
                session.add(
                    ItemEnrichment(
                        item_id=items_to_add[1].id,
                        model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                        status="failed",
                        error_message="EnrichmentParseError: invalid JSON after 2 retries",
                        is_current=True,
                    )
                )
                await session.flush()

                # Also seed worker-owned outage + LLM metrics for System Health UI verification
                await execute_synced(
                    session,
                    sa.text(
                        "UPDATE app_settings SET llm_unavailable_since = now() - interval '10 minutes', "
                        "llm_last_error = 'Connection refused (test outage)' WHERE id = 1"
                    ),
                    lambda _r: [],
                )
                session.add(
                    StageMetric(
                        job_type="enrich_item",
                        feed_id=feed_alpha.id,
                        item_id=items_to_add[0].id,
                        model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                        status="ok",
                        queue_wait_ms=120,
                        duration_ms=5400,
                        llm_prompt_ms=510,
                        llm_gen_ms=4800,
                        prompt_tokens=740,
                        completion_tokens=230,
                        readiness_lag_ms=6200,
                        created_at=now - timedelta(minutes=5),
                    )
                )

            if getattr(args, "cluster_fixtures", False) and len(items_to_add) >= 5:
                c1_id = uuid.uuid4()
                c2_id = uuid.uuid4()
                c1 = Cluster(
                    id=c1_id,
                    representative_item_id=items_to_add[0].id,
                    title=items_to_add[0].title,
                    max_relevance_tier=5,
                    item_count=3,
                    first_seen_at=items_to_add[2].fetched_at,
                    last_seen_at=items_to_add[0].fetched_at,
                    updated_at=now,
                )
                c2 = Cluster(
                    id=c2_id,
                    representative_item_id=items_to_add[3].id,
                    title=items_to_add[3].title,
                    max_relevance_tier=4,
                    item_count=2,
                    first_seen_at=items_to_add[4].fetched_at,
                    last_seen_at=items_to_add[3].fetched_at,
                    updated_at=now,
                )
                session.add_all([c1, c2])
                await session.flush()

                for idx in (0, 1, 2):
                    items_to_add[idx].cluster_id = c1_id
                    items_to_add[idx].cluster_match_reason = (
                        "singleton" if idx == 0 else "exact_url" if idx == 1 else "embedding_auto"
                    )
                for idx in (3, 4):
                    items_to_add[idx].cluster_id = c2_id
                    items_to_add[idx].cluster_match_reason = (
                        "singleton" if idx == 3 else "embedding_auto"
                    )
                await session.flush()

                session.add_all(
                    [
                        ItemEnrichment(
                            item_id=items_to_add[0].id,
                            model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                            status="completed",
                            tldr="Primary story summary on distributed storage.",
                            takeaways=["Shared takeaway one", "Shared takeaway two"],
                            depth_type="deep-dive",
                            relevance_tier=5,
                            relevance_rationale="High-signal systems story.",
                            is_current=True,
                        ),
                        ItemEnrichment(
                            item_id=items_to_add[1].id,
                            model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                            status="inherited",
                            inherited_from_item_id=items_to_add[0].id,
                            tldr="Primary story summary on distributed storage.",
                            takeaways=["Shared takeaway one", "Shared takeaway two"],
                            depth_type="deep-dive",
                            relevance_tier=5,
                            relevance_rationale="High-signal systems story.",
                            is_current=True,
                        ),
                        ItemEnrichment(
                            item_id=items_to_add[3].id,
                            model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                            status="completed",
                            tldr="Second clustered story for offline split testing.",
                            takeaways=["Split test takeaway"],
                            depth_type="news-brief",
                            relevance_tier=4,
                            relevance_rationale="Relevant cluster.",
                            is_current=True,
                        ),
                    ]
                )
                await session.flush()
                events.append(SyncEvent("cluster", c1_id, "upsert"))
                events.append(SyncEvent("cluster", c2_id, "upsert"))
                out["cluster_ids"] = [str(c1_id), str(c2_id)]

            if args.research_fixtures and len(items_to_add) >= 1:
                target_item = items_to_add[0]
                session.add(
                    ItemEnrichment(
                        item_id=target_item.id,
                        model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                        status="completed",
                        tldr="Analysis of next-generation attention kernel scaling.",
                        takeaways=[
                            "Introduces fused warp-specialized kernels.",
                            "Benchmarked on H200 clusters at 128K sequence length.",
                        ],
                        depth_type="paper-report",
                        relevance_tier=5,
                        relevance_rationale="Directly matches distributed systems and ML profile.",
                        research_context=(
                            "ArXiv primary paper confirms QuantumTensorZero achieves 2.8x "
                            "throughput on H200 GPUs with zero accuracy regression."
                        ),
                        is_current=True,
                    )
                )
                session.add_all(
                    [
                        ResearchSource(
                            id=uuid.uuid4(),
                            item_id=target_item.id,
                            source_url="https://arxiv.org/pdf/2601.42424.pdf",
                            canonical_source_url="https://arxiv.org/pdf/2601.42424.pdf",
                            source_type="arxiv",
                            title="QuantumTensorZero Paper",
                            trigger_reason="feed_policy",
                            fetch_status="ok",
                            hop_depth=1,
                            extracted_excerpt="QuantumTensorZero primary paper excerpt.",
                            truncated=False,
                            page_count=16,
                            content_bytes=2_400_000,
                            content_fetched_at=now - timedelta(seconds=10),
                            fetched_at=now - timedelta(seconds=10),
                            created_at=now - timedelta(seconds=10),
                        ),
                        ResearchSource(
                            id=uuid.uuid4(),
                            item_id=target_item.id,
                            source_url="https://example.org/appendix.pdf",
                            canonical_source_url="https://example.org/appendix.pdf",
                            source_type="pdf",
                            title="Appendix Benchmarks PDF",
                            trigger_reason="feed_policy",
                            fetch_status="skipped_guardrail",
                            hop_depth=1,
                            error_message=(
                                'PDF fetching is disabled for this feed (enable "Fetch PDFs '
                                'for this feed" to parse)'
                            ),
                            fetched_at=now,
                            created_at=now,
                        ),
                    ]
                )
                await session.flush()

            if getattr(args, "digest_fixtures", False):
                feed_digest = Feed(
                    id=uuid.uuid4(),
                    category_id=cat_tech.id,
                    feed_url="https://digest.example.com/rss.xml",
                    site_url="https://digest.example.com",
                    title="Daily Tech Digest",
                    status="active",
                    health_state="healthy",
                    poll_interval_minutes=60,
                    last_fetched_at=now - timedelta(minutes=5),
                    last_success_at=now - timedelta(minutes=5),
                    curation_instructions="Highlight systems and database breakthroughs.",
                    content_kind="digest",
                    config_version=1,
                )
                feed_suggested = Feed(
                    id=uuid.uuid4(),
                    category_id=cat_science.id,
                    feed_url="https://suggested.example.com/feed.xml",
                    site_url="https://suggested.example.com",
                    title="Weekly Links Dispatch",
                    status="active",
                    health_state="healthy",
                    poll_interval_minutes=60,
                    last_fetched_at=now - timedelta(minutes=12),
                    last_success_at=now - timedelta(minutes=12),
                    curation_instructions="",
                    content_kind="article",
                    suggested_content_kind="digest",
                    content_kind_suggestion_dismissed=False,
                    config_version=1,
                )
                session.add_all([feed_digest, feed_suggested])
                await session.flush()
                events.append(SyncEvent("feed", feed_digest.id, "upsert"))
                events.append(SyncEvent("feed", feed_suggested.id, "upsert"))

                matched_alpha_item = items_to_add[0] if items_to_add else None
                digest_item = Item(
                    id=uuid.uuid4(),
                    feed_id=feed_digest.id,
                    guid="digest-issue-101",
                    raw_url="https://digest.example.com/issues/101",
                    canonical_url="https://digest.example.com/issues/101",
                    title="Daily Tech Digest #101: Storage & Compilers",
                    author="Digest Editors",
                    published_at=now - timedelta(seconds=30),
                    fetched_at=now - timedelta(seconds=30),
                    raw_summary="<p>Issue #101 covering storage engines, compilers, and sponsor.</p>",
                    extracted_text="Issue #101 full digest text.",
                    extraction_status="ok",
                    state="unread",
                    is_starred=False,
                    read_state_updated_at=now - timedelta(seconds=30),
                    starred_updated_at=now - timedelta(seconds=30),
                )
                teaser_item = Item(
                    id=uuid.uuid4(),
                    feed_id=feed_digest.id,
                    guid="digest-issue-102-paid",
                    raw_url="https://digest.example.com/issues/102-paid",
                    canonical_url="https://digest.example.com/issues/102-paid",
                    title="Daily Tech Digest #102 (Paid Subscriber Edition)",
                    author="Digest Editors",
                    published_at=now - timedelta(seconds=45),
                    fetched_at=now - timedelta(seconds=45),
                    raw_summary="<p>Preview only — this post is for paid subscribers.</p>",
                    extracted_text="Preview only.",
                    extraction_status="ok",
                    state="unread",
                    is_starred=False,
                    read_state_updated_at=now - timedelta(seconds=45),
                    starred_updated_at=now - timedelta(seconds=45),
                )
                suggested_item = Item(
                    id=uuid.uuid4(),
                    feed_id=feed_suggested.id,
                    guid="suggested-issue-1",
                    raw_url="https://suggested.example.com/issues/1",
                    canonical_url="https://suggested.example.com/issues/1",
                    title="Weekly Links Dispatch #1",
                    author="Links Team",
                    published_at=now - timedelta(seconds=60),
                    fetched_at=now - timedelta(seconds=60),
                    raw_summary="<p>Ten links from across engineering blogs.</p>",
                    extracted_text="Ten links from across engineering blogs.",
                    extraction_status="ok",
                    state="unread",
                    is_starred=False,
                    read_state_updated_at=now - timedelta(seconds=60),
                    starred_updated_at=now - timedelta(seconds=60),
                )
                session.add_all([digest_item, teaser_item, suggested_item])
                await session.flush()
                items_to_add.extend([digest_item, teaser_item, suggested_item])

                also_in_payload: list[dict[str, Any]] = []
                if matched_alpha_item is not None:
                    also_in_payload.append(
                        {
                            "item_id": str(matched_alpha_item.id),
                            "feed_id": str(feed_alpha.id),
                            "feed_title": feed_alpha.title,
                            "item_title": matched_alpha_item.title,
                            "match_type": "exact_url",
                            "similarity": None,
                        }
                    )

                session.add_all(
                    [
                        ItemEnrichment(
                            item_id=digest_item.id,
                            model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                            status="completed",
                            tldr="Roundup of storage engines and compiler benchmarks.",
                            takeaways=[
                                "Zero-copy NVMe storage engine halves p99 latency.",
                                "Incremental linker cuts Rust rebuild times.",
                            ],
                            depth_type="news-brief",
                            relevance_tier=5,
                            relevance_rationale="High-signal storage & systems stories.",
                            digest_entries=[
                                {
                                    "entry_id": "e_storage",
                                    "ordinal": 0,
                                    "section": "Systems",
                                    "headline": "Zero-Copy NVMe Storage Engine",
                                    "source_excerpt": "New io_uring storage engine achieves 2x throughput.",
                                    "gist": "io_uring zero-copy engine doubles sustained write throughput.",
                                    "relevance_tier": 5,
                                    "relevance_rationale": "Core database systems breakthrough.",
                                    "links": [
                                        {
                                            "url": "https://storage.example.org/nvme-paper",
                                            "canonical_url": "https://storage.example.org/nvme-paper",
                                            "domain": "storage.example.org",
                                            "anchor": "Read the paper",
                                        }
                                    ],
                                    "timestamp": None,
                                    "timestamp_seconds": None,
                                    "sponsored": False,
                                    "text_source": "feed_html",
                                    "gist_source": "digest_llm",
                                    "research_context": None,
                                    "also_in_feeds": also_in_payload,
                                },
                                {
                                    "entry_id": "e_linker",
                                    "ordinal": 1,
                                    "section": "Tooling",
                                    "headline": "Minor CSS Grid Tweak",
                                    "source_excerpt": "Small layout tip for marketing banners.",
                                    "gist": "Quick CSS grid alignment tip.",
                                    "relevance_tier": 2,
                                    "relevance_rationale": "Low relevance to backend systems.",
                                    "links": [
                                        {
                                            "url": "https://css.example.org/grid-tip",
                                            "canonical_url": "https://css.example.org/grid-tip",
                                            "domain": "css.example.org",
                                            "anchor": "CSS tip",
                                        }
                                    ],
                                    "timestamp": None,
                                    "timestamp_seconds": None,
                                    "sponsored": False,
                                    "text_source": "feed_html",
                                    "gist_source": "digest_llm",
                                    "research_context": None,
                                    "also_in_feeds": [],
                                },
                                {
                                    "entry_id": "e_sponsor",
                                    "ordinal": 2,
                                    "section": "Sponsors",
                                    "headline": "Acme Cloud Observability (Sponsor)",
                                    "source_excerpt": "Start your 14-day free trial with Acme Cloud.",
                                    "gist": None,
                                    "relevance_tier": None,
                                    "relevance_rationale": None,
                                    "links": [
                                        {
                                            "url": "https://acme.example.org/trial",
                                            "canonical_url": "https://acme.example.org/trial",
                                            "domain": "acme.example.org",
                                            "anchor": "Try Acme",
                                        }
                                    ],
                                    "timestamp": None,
                                    "timestamp_seconds": None,
                                    "sponsored": True,
                                    "text_source": "feed_html",
                                    "gist_source": None,
                                    "research_context": None,
                                    "also_in_feeds": [],
                                },
                            ],
                            digest_teaser_kind=None,
                            is_current=True,
                        ),
                        ItemEnrichment(
                            item_id=teaser_item.id,
                            model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                            status="completed",
                            tldr="Paid subscriber issue preview.",
                            takeaways=["Preview only available in RSS feed."],
                            depth_type="news-brief",
                            relevance_tier=3,
                            relevance_rationale="Paywalled digest teaser.",
                            digest_entries=[],
                            digest_teaser_kind="paid_paywall",
                            is_current=True,
                        ),
                    ]
                )
                await session.flush()
                out["digest_feed_id"] = str(feed_digest.id)
                out["suggested_feed_id"] = str(feed_suggested.id)
                out["digest_item_id"] = str(digest_item.id)
                out["teaser_item_id"] = str(teaser_item.id)
                out["suggested_item_id"] = str(suggested_item.id)

            if getattr(args, "audio_fixtures", False):
                feed_podcast = Feed(
                    id=uuid.uuid4(),
                    category_id=cat_tech.id,
                    feed_url="https://pod.example.net/feed.xml",
                    site_url="https://pod.example.net",
                    title="Kernel Sandbox Podcast",
                    status="active",
                    health_state="healthy",
                    poll_interval_minutes=60,
                    last_fetched_at=now - timedelta(minutes=2),
                    last_success_at=now - timedelta(minutes=2),
                    curation_instructions="Focus on Linux security and systems.",
                    content_kind="podcast",
                    audio_policy={"mode": "on_demand", "language": None, "keep_audio_days": None},
                    config_version=1,
                )
                session.add(feed_podcast)
                await session.flush()
                events.append(SyncEvent("feed", feed_podcast.id, "upsert"))

                pod_ep_ts = now - timedelta(seconds=20)
                pod_item = Item(
                    id=uuid.uuid4(),
                    feed_id=feed_podcast.id,
                    guid="pod-ep-42-guid",
                    raw_url="https://pod.example.net/ep-42",
                    canonical_url="https://pod.example.net/ep-42",
                    title="Ep 42: Linux Seccomp & Audio Pipelines",
                    author="Host & Guest",
                    published_at=pod_ep_ts,
                    fetched_at=pod_ep_ts,
                    raw_summary="<p>Short show notes for Ep 42.</p>",
                    extracted_text="Short show notes for Ep 42.",
                    extraction_status="ok",
                    enclosure_url="https://cdn.example.net/ep42.mp3",
                    enclosure_type="audio/mpeg",
                    transcript_status="none",
                    state="unread",
                    is_starred=False,
                    read_state_updated_at=pod_ep_ts,
                    starred_updated_at=pod_ep_ts,
                )
                pod_uncached_ts = now - timedelta(seconds=25)
                pod_uncached = Item(
                    id=uuid.uuid4(),
                    feed_id=feed_podcast.id,
                    guid="pod-ep-43-guid",
                    raw_url="https://pod.example.net/ep-43",
                    canonical_url="https://pod.example.net/ep-43",
                    title="Ep 43: Uncached Server Transcript",
                    author="Host",
                    published_at=pod_uncached_ts,
                    fetched_at=pod_uncached_ts,
                    raw_summary="<p>Show notes for Ep 43.</p>",
                    extracted_text="Show notes for Ep 43.",
                    extraction_status="ok",
                    enclosure_url="https://cdn.example.net/ep43.mp3",
                    enclosure_type="audio/mpeg",
                    transcript_status="ready",
                    state="unread",
                    is_starred=False,
                    read_state_updated_at=pod_uncached_ts,
                    starred_updated_at=pod_uncached_ts,
                )
                session.add_all([pod_item, pod_uncached])
                await session.flush()
                items_to_add.extend([pod_item, pod_uncached])

                session.add(
                    ItemEnrichment(
                        item_id=pod_item.id,
                        model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                        status="completed",
                        tldr="Episode covering Linux seccomp BPF isolation.",
                        takeaways=["Seccomp blocks TCP and io_uring in media subprocesses."],
                        depth_type="discussion",
                        relevance_tier=5,
                        relevance_rationale="Core systems security.",
                        digest_entries=[
                            {
                                "entry_id": "e_spoken",
                                "ordinal": 0,
                                "section": "Topics",
                                "headline": "Zero-link spoken topic on seccomp BPF",
                                "source_excerpt": "Brief chapter note.",
                                "gist": "Discusses seccomp BPF syscall filtering.",
                                "relevance_tier": 5,
                                "relevance_rationale": "High relevance.",
                                "links": [],
                                "timestamp_start_s": 65,
                                "sponsored": False,
                                "gist_source": "show_notes",
                                "research_context": None,
                                "covered_by_item_ids": [],
                            }
                        ],
                        digest_teaser_kind=None,
                        is_current=True,
                    )
                )
                uncached_text = "Uncached episode discussing eBPF ring buffers cleanly."
                session.add(
                    ItemTranscript(
                        id=uuid.uuid4(),
                        item_id=pod_uncached.id,
                        source="local",
                        engine="whisper.cpp",
                        model="large-v3-turbo-q8_0",
                        language="en",
                        audio_duration_s=900,
                        word_count=len(uncached_text.split()),
                        char_count=len(uncached_text),
                        segment_count=1,
                        text=uncached_text,
                        segments=[
                            {
                                "start_ms": 0,
                                "end_ms": 5000,
                                "text": uncached_text,
                                "speaker": "Host",
                            }
                        ],
                        quality_flags=[],
                        is_current=True,
                        created_at=now,
                    )
                )
                await session.flush()
                out["podcast_feed_id"] = str(feed_podcast.id)
                out["podcast_item_id"] = str(pod_item.id)
                out["podcast_uncached_item_id"] = str(pod_uncached.id)

            for item in items_to_add:
                events.append(SyncEvent("item", item.id, "upsert"))

            await sync_log.record(session, events)

            if args.health_fixtures:
                run1 = PipelineRun(
                    trigger="scheduler_window",
                    stages=["poll_feed", "extract_content"],
                    status="completed",
                    started_at=now - timedelta(minutes=30),
                    finished_at=now - timedelta(minutes=29),
                    duration_ms=4200,
                    items_polled=12,
                    items_extracted=10,
                    jobs_failed=0,
                    total_llm_ms=0,
                )
                run2 = PipelineRun(
                    trigger="manual",
                    stages=["poll_feed", "extract_content"],
                    status="partial",
                    started_at=now - timedelta(hours=2),
                    finished_at=now - timedelta(hours=2) + timedelta(seconds=8),
                    duration_ms=8100,
                    items_polled=8,
                    items_extracted=6,
                    jobs_failed=2,
                    total_llm_ms=0,
                )
                session.add_all([run1, run2])
                await session.flush()

                metrics = [
                    StageMetric(
                        run_id=run1.id,
                        job_type="poll_feed",
                        feed_id=feed_alpha.id,
                        status="ok",
                        queue_wait_ms=15,
                        duration_ms=220,
                        created_at=now - timedelta(minutes=29),
                    ),
                    StageMetric(
                        run_id=run1.id,
                        job_type="poll_feed",
                        feed_id=feed_beta.id,
                        status="failed",
                        queue_wait_ms=20,
                        duration_ms=510,
                        created_at=now - timedelta(minutes=28),
                    ),
                    StageMetric(
                        run_id=run1.id,
                        job_type="extract_content",
                        feed_id=feed_alpha.id,
                        status="ok",
                        queue_wait_ms=30,
                        duration_ms=840,
                        created_at=now - timedelta(minutes=27),
                    ),
                    StageMetric(
                        run_id=run2.id,
                        job_type="poll_feed",
                        feed_id=feed_alpha.id,
                        status="ok",
                        queue_wait_ms=10,
                        duration_ms=180,
                        created_at=now - timedelta(days=5),
                    ),
                ]
                session.add_all(metrics)

                dl_retry = Job(
                    job_type="poll_feed",
                    dedupe_key=f"poll_feed:{feed_beta.id}:dl1",
                    payload={"feed_id": str(feed_beta.id)},
                    feed_id=feed_beta.id,
                    status="failed",
                    attempts=5,
                    max_attempts=5,
                    last_error="HTTP 503 after 5 attempts",
                )
                dl_dismiss = Job(
                    job_type="extract_content",
                    dedupe_key=f"extract_content:{items_to_add[0].id}:dl2",
                    payload={"item_id": str(items_to_add[0].id)},
                    feed_id=feed_alpha.id,
                    item_id=items_to_add[0].id,
                    status="failed",
                    attempts=5,
                    max_attempts=5,
                    last_error="Extractor subprocess timeout",
                )
                session.add_all([dl_retry, dl_dismiss])
                await session.flush()
                out["dead_letter_job_ids"] = [dl_retry.id, dl_dismiss.id]

            pairing = await create_pairing_code(
                session, device_name="E2E Ubuntu Laptop", platform="ubuntu"
            )
            await session.commit()

            out["pairing_code"] = pairing.code
            out["category_ids"] = {
                "tech": str(cat_tech.id),
                "science": str(cat_science.id),
                "temp": str(cat_temp.id),
            }
            out["feed_ids"] = {
                "alpha": str(feed_alpha.id),
                "beta": str(feed_beta.id),
            }
            if feed_broken is not None:
                out["feed_ids"]["broken"] = str(feed_broken.id)
            out["item_ids"] = [str(i.id) for i in items_to_add]

        # Populate PostgreSQL FTS search_vector for connected search tests
        await reindex_all_items(factory)

        return out
    finally:
        await engine.dispose()


async def cmd_pair_code(args: argparse.Namespace) -> dict[str, Any]:
    engine = build_engine(get_db_url(), strict_sync_guard=True)
    factory = build_sessionmaker(engine, strict_sync_guard=True)
    try:
        async with factory() as session:
            created = await create_pairing_code(
                session, device_name=args.name, platform=args.platform
            )
            await session.commit()
            return {"code": created.code}
    finally:
        await engine.dispose()


async def cmd_delete_category(args: argparse.Namespace) -> dict[str, Any]:
    engine = build_engine(get_db_url(), strict_sync_guard=True)
    factory = build_sessionmaker(engine, strict_sync_guard=True)
    try:
        cat_id = uuid.UUID(args.category_id)
        async with factory() as session:
            cat = await session.get(Category, cat_id)
            if cat is None:
                raise RuntimeError(f"Category not found: {cat_id}")
            await session.delete(cat)
            await sync_log.record(session, [SyncEvent("category", cat_id, "delete")])
            await session.commit()
            return {"deleted": str(cat_id)}
    finally:
        await engine.dispose()


async def cmd_bump_feed_version(args: argparse.Namespace) -> dict[str, Any]:
    engine = build_engine(get_db_url(), strict_sync_guard=True)
    factory = build_sessionmaker(engine, strict_sync_guard=True)
    try:
        feed_id = uuid.UUID(args.feed_id)
        async with factory() as session:
            feed = await session.get(Feed, feed_id)
            if feed is None:
                raise RuntimeError(f"Feed not found: {feed_id}")
            feed.curation_instructions = args.instructions
            feed.config_version += 1
            feed.updated_at = datetime.now(UTC)
            await sync_log.record(session, [SyncEvent("feed", feed.id, "upsert")])
            await session.commit()
            return {"feed_id": str(feed.id), "config_version": feed.config_version}
    finally:
        await engine.dispose()


async def cmd_query_state(_args: argparse.Namespace) -> dict[str, Any]:
    engine = build_engine(get_db_url(), strict_sync_guard=True)
    factory = build_sessionmaker(engine, strict_sync_guard=True)
    try:
        async with factory() as session:
            items = (await session.execute(sa.select(Item))).scalars().all()
            clusters = (await session.execute(sa.select(Cluster))).scalars().all()
            exclusion_count = int(
                (
                    await session.execute(sa.select(sa.func.count()).select_from(ClusterExclusion))
                ).scalar_one()
            )
            feeds = (await session.execute(sa.select(Feed))).scalars().all()
            jobs = (await session.execute(sa.select(Job))).scalars().all()
            devices = (await session.execute(sa.select(Device))).scalars().all()
            fb_events = (await session.execute(sa.select(FeedbackEvent))).scalars().all()
            sync_mutation_count = int(
                (
                    await session.execute(sa.select(sa.func.count()).select_from(SyncMutation))
                ).scalar_one()
            )
            return {
                "sync_mutation_count": sync_mutation_count,
                "cluster_exclusion_count": exclusion_count,
                "clusters": {
                    str(c.id): {
                        "item_count": c.item_count,
                        "representative_item_id": (
                            str(c.representative_item_id) if c.representative_item_id else None
                        ),
                    }
                    for c in clusters
                },
                "items": {
                    str(i.id): {
                        "state": i.state,
                        "is_starred": i.is_starred,
                        "title": i.title,
                        "cluster_id": str(i.cluster_id) if i.cluster_id else None,
                        "transcript_status": i.transcript_status,
                    }
                    for i in items
                },
                "feeds": {
                    str(f.id): {
                        "title": f.title,
                        "status": f.status,
                        "category_id": str(f.category_id) if f.category_id else None,
                        "config_version": f.config_version,
                        "curation_instructions": f.curation_instructions,
                        "content_kind": f.content_kind,
                        "suggested_content_kind": f.suggested_content_kind,
                        "content_kind_suggestion_dismissed": f.content_kind_suggestion_dismissed,
                        "research_policy": dict(f.research_policy or {}),
                        "audio_policy": dict(f.audio_policy or {}),
                    }
                    for f in feeds
                },
                "jobs": {
                    str(j.id): {
                        "status": j.status,
                        "job_type": j.job_type,
                        "item_id": str(j.item_id) if j.item_id else None,
                    }
                    for j in jobs
                },
                "devices": {
                    str(d.id): {
                        "name": d.name,
                        "revoked_at": d.revoked_at.isoformat() if d.revoked_at else None,
                    }
                    for d in devices
                },
                "feedback_events": [
                    {
                        "id": str(ev.id),
                        "target_type": ev.target_type,
                        "target_id": str(ev.target_id),
                        "feedback_type": ev.feedback_type,
                        "reason_text": ev.reason_text,
                        "archived_at": ev.archived_at.isoformat() if ev.archived_at else None,
                    }
                    for ev in fb_events
                ],
            }
    finally:
        await engine.dispose()


async def cmd_bump_interest_profile(args: argparse.Namespace) -> dict[str, Any]:
    engine = build_engine(get_db_url(), strict_sync_guard=True)
    factory = build_sessionmaker(engine, strict_sync_guard=True)
    try:
        async with factory() as session:
            active = (
                await session.execute(
                    sa.select(InterestProfile).where(InterestProfile.is_active.is_(True))
                )
            ).scalar_one()
            active.is_active = False
            await session.flush()
            new_row = InterestProfile(
                id=uuid.uuid4(),
                version=active.version + 1,
                profile_markdown=args.markdown,
                is_active=True,
            )
            session.add(new_row)
            await session.flush()
            await sync_log.record(
                session, [SyncEvent("interest_profile", INTEREST_PROFILE_ENTITY_ID, "upsert")]
            )
            await session.commit()
            return {"version": new_row.version}
    finally:
        await engine.dispose()


async def cmd_complete_entry_dig_deeper(args: argparse.Namespace) -> dict[str, Any]:
    """Simulate worker completing per-entry Dig Deeper (ResearchSource + digest_entries patch)."""
    engine = build_engine(get_db_url(), strict_sync_guard=True)
    factory = build_sessionmaker(engine, strict_sync_guard=True)
    try:
        item_uuid = uuid.UUID(args.item_id)
        entry_id = str(args.entry_id)
        now = datetime.now(UTC)
        async with factory() as session:
            enr = (
                await session.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == item_uuid,
                        ItemEnrichment.is_current.is_(True),
                    )
                )
            ).scalar_one()
            cloned = [dict(e) for e in (enr.digest_entries or [])]
            found = False
            for e in cloned:
                if e.get("entry_id") == entry_id:
                    e["research_context"] = args.research_context
                    found = True
                    break
            if not found:
                raise RuntimeError(f"Entry {entry_id} not found on item {item_uuid}")
            enr.digest_entries = cloned
            session.add(
                ResearchSource(
                    id=uuid.uuid4(),
                    item_id=item_uuid,
                    entry_id=entry_id,
                    source_url=args.source_url,
                    canonical_source_url=args.source_url,
                    source_type="html",
                    title=args.source_title,
                    extracted_excerpt="Primary benchmark confirms 2x sustained NVMe write throughput.",
                    trigger_reason="user_request",
                    fetch_status="ok",
                    hop_depth=1,
                    fetched_at=now,
                    content_fetched_at=now,
                    created_at=now,
                )
            )
            await sync_log.record(session, [SyncEvent("item", item_uuid, "upsert")])
            await session.commit()
            return {"ok": True}
    finally:
        await engine.dispose()


async def cmd_complete_transcription(args: argparse.Namespace) -> dict[str, Any]:
    """Simulate worker completing transcription + digest entry grounding for an E2E episode."""
    engine = build_engine(get_db_url(), strict_sync_guard=True)
    factory = build_sessionmaker(engine, strict_sync_guard=True)
    try:
        item_uuid = uuid.UUID(args.item_id)
        now = datetime.now(UTC)
        async with factory() as session:
            item = await session.get(Item, item_uuid)
            if item is None:
                raise RuntimeError(f"Item not found: {item_uuid}")
            # Mark prior transcripts non-current via ORM (respects strict_sync_guard)
            existing_trs = (
                await session.execute(
                    sa.select(ItemTranscript).where(
                        ItemTranscript.item_id == item_uuid,
                        ItemTranscript.is_current.is_(True),
                    )
                )
            ).scalars().all()
            for old_tr in existing_trs:
                old_tr.is_current = False
            await session.flush()
            seg0 = "Welcome to <script>window.__xssTranscript=1</script> kernel sandboxing."
            seg1 = "Deep dive into unique_spoken_sandboxing_term and io_uring seccomp BPF filters."
            full_txt = f"{seg0} {seg1}"
            session.add(
                ItemTranscript(
                    id=uuid.uuid4(),
                    item_id=item_uuid,
                    source="local",
                    engine="whisper.cpp",
                    model="large-v3-turbo-q8_0",
                    language="en",
                    audio_duration_s=1200,
                    word_count=len(full_txt.split()),
                    char_count=len(full_txt),
                    segment_count=2,
                    text=full_txt,
                    segments=[
                        {"start_ms": 0, "end_ms": 5000, "text": seg0, "speaker": "Host"},
                        {"start_ms": 65000, "end_ms": 72000, "text": seg1, "speaker": "Guest"},
                    ],
                    quality_flags=[],
                    is_current=True,
                    created_at=now,
                )
            )
            item.transcript_status = "ready"
            item.transcript_error = None
            enr = (
                await session.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == item_uuid,
                        ItemEnrichment.is_current.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if enr is not None and enr.digest_entries:
                cloned = [dict(e) for e in enr.digest_entries]
                cloned[0]["gist_source"] = "transcript"
                cloned[0]["research_context"] = (
                    "Grounded from episode transcript: seccomp BPF blocks TCP and io_uring."
                )
                enr.digest_entries = cloned
            await sync_log.record(session, [SyncEvent("item", item_uuid, "upsert")])
            await session.commit()
        await reindex_all_items(factory)
        return {"ok": True}
    finally:
        await engine.dispose()


async def cmd_seed_ab_trial(_args: argparse.Namespace) -> dict[str, Any]:
    """Seed an active blind A/B trial + shadow enrichment pair on the first enriched item (1l-T15)."""
    import secrets

    db_url = get_db_url()
    ensure_migrated(db_url)
    engine = build_engine(db_url, strict_sync_guard=True)
    factory = build_sessionmaker(engine, strict_sync_guard=True)
    try:
        async with factory() as session:
            row = (
                await session.execute(
                    sa.select(Item, ItemEnrichment)
                    .join(
                        ItemEnrichment,
                        sa.and_(
                            ItemEnrichment.item_id == Item.id,
                            ItemEnrichment.is_current.is_(True),
                            ItemEnrichment.trial_id.is_(None),
                        ),
                    )
                    .where(ItemEnrichment.status == "completed")
                    .order_by(Item.fetched_at.desc())
                    .limit(1)
                )
            ).first()
            if row is None:
                raise RuntimeError("No enriched item found to seed blind A/B pair")
            item, baseline = row
            now = datetime.now(UTC)
            trial = ModelAbTrial(
                id=uuid.uuid4(),
                name="qwen3.5 vs qwen4 E2E",
                status="active",
                baseline_model="qwen3.5:35b-a3b-q8_0",
                baseline_num_ctx=8192,
                candidate_model="qwen4:35b-a3b",
                candidate_num_ctx=8192,
                daily_shadow_quota=10,
                queue_pause_threshold=20,
                order_salt=secrets.token_hex(32),
                notes="E2E seeded trial",
                started_at=now,
                created_at=now,
                updated_at=now,
            )
            session.add(trial)
            await session.flush()
            # Normalize baseline model_name/num_ctx to match trial baseline
            with bypass_sync_guard():
                baseline.model_name = "qwen3.5:35b-a3b-q8_0"
                baseline.num_ctx = 8192
                await session.flush()
                shadow = ItemEnrichment(
                    id=uuid.uuid4(),
                    item_id=item.id,
                    is_current=False,
                    status="completed",
                    prompt_config_id=baseline.prompt_config_id,
                    user_prompt_config_id=baseline.user_prompt_config_id,
                    interest_profile_version=baseline.interest_profile_version,
                    model_name="qwen4:35b-a3b",
                    num_ctx=8192,
                    tldr="Candidate model TL;DR for E2E blind comparison.",
                    takeaways=["Candidate insight one.", "Candidate insight two."],
                    depth_type=baseline.depth_type or "deep-dive",
                    relevance_tier=5,
                    relevance_rationale="Candidate rationale highlighting technical depth.",
                    feed_instructions_hash=baseline.feed_instructions_hash,
                    trial_id=trial.id,
                    baseline_enrichment_id=baseline.id,
                    created_at=now,
                )
                session.add(shadow)
                await session.commit()
            return {"trial_id": str(trial.id), "item_id": str(item.id)}
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="E2E backend helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_seed = sub.add_parser("reset-and-seed")
    p_seed.add_argument("--items", type=int, default=6)
    p_seed.add_argument("--hostile", action="store_true")
    p_seed.add_argument("--health-fixtures", action="store_true")
    p_seed.add_argument("--include-expired", action="store_true")
    p_seed.add_argument("--enriched-fixtures", action="store_true")
    p_seed.add_argument("--cluster-fixtures", action="store_true")
    p_seed.add_argument("--research-fixtures", action="store_true")
    p_seed.add_argument("--digest-fixtures", action="store_true")
    p_seed.add_argument("--audio-fixtures", action="store_true")

    p_pair = sub.add_parser("pair-code")
    p_pair.add_argument("--name", default="Second Device")
    p_pair.add_argument("--platform", default="ubuntu")

    p_del_cat = sub.add_parser("delete-category")
    p_del_cat.add_argument("category_id")

    p_bump = sub.add_parser("bump-feed-version")
    p_bump.add_argument("feed_id")
    p_bump.add_argument("--instructions", required=True)

    p_bump_ip = sub.add_parser("bump-interest-profile")
    p_bump_ip.add_argument("--markdown", required=True)

    p_dd = sub.add_parser("complete-entry-dig-deeper")
    p_dd.add_argument("item_id")
    p_dd.add_argument("entry_id")
    p_dd.add_argument("--research-context", required=True)
    p_dd.add_argument("--source-url", default="https://storage.example.org/nvme-paper")
    p_dd.add_argument("--source-title", default="NVMe Zero-Copy Paper")

    p_tr = sub.add_parser("complete-transcription")
    p_tr.add_argument("item_id")

    sub.add_parser("seed-ab-trial")
    sub.add_parser("query-state")

    args = parser.parse_args()
    handlers = {
        "reset-and-seed": cmd_reset_and_seed,
        "pair-code": cmd_pair_code,
        "delete-category": cmd_delete_category,
        "bump-feed-version": cmd_bump_feed_version,
        "bump-interest-profile": cmd_bump_interest_profile,
        "complete-entry-dig-deeper": cmd_complete_entry_dig_deeper,
        "complete-transcription": cmd_complete_transcription,
        "seed-ab-trial": cmd_seed_ab_trial,
        "query-state": cmd_query_state,
    }
    res = asyncio.run(handlers[args.cmd](args))
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
