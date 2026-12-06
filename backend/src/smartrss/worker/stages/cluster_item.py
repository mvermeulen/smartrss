"""Deduplication, versioned embedding & story clustering worker stage (1e §5, §6)."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from smartrss.config import Settings, get_settings
from smartrss.db.models import (
    AppSettings,
    Cluster,
    Feed,
    Item,
    ItemEmbedding,
    ItemEnrichment,
    Job,
    format_pgvector_literal,
)
from smartrss.db.sync_log import SyncEvent, execute_synced, sync_log
from smartrss.domain.clustering import (
    ENRICHED_STATUSES,
    MAX_AUTO_CLUSTER_SIZE,
    ClusterCandidate,
    ClusterMemberInfo,
    build_embedding_input,
    cosine_similarity,
    is_dedupable_canonical_url,
    pick_best_semantic_candidate,
    resolve_embedding_template,
    resolve_model_thresholds,
    select_cluster_representative,
)
from smartrss.domain.fts_text import strip_html_to_plain_text
from smartrss.domain.llm_config import EffectiveLLMConfig
from smartrss.jobs.locks import LOCK_LLM_SLOT, advisory_session_lock
from smartrss.jobs.queue import (
    complete_job_with_payload,
    enqueue_job,
)
from smartrss.llm.adapter import (
    LLMAdapter,
    LLMAuthError,
    LLMClientError,
    LLMConfigOverflowError,
    LLMModelNotFoundError,
    LLMResponseTooLargeError,
    LLMUnavailableError,
    LLMUnconfiguredError,
)

logger = logging.getLogger(__name__)

DEFAULT_CLUSTER_MAX_ATTEMPTS = 3
BACKFILL_CHUNK_SIZE = 500
SEMANTIC_RECOVERY_BATCH_SIZE = 50
SEMANTIC_RECOVERY_PRIORITY = 85


class BreakerLike(Protocol):
    is_open: bool
    half_open: bool

    def record_success(self) -> None: ...

    def record_outage(self, *, reason: str, error: str, now_mono: float | None = None) -> int: ...

    def check_client_error_escalation(
        self, *, signature: tuple[int, str], item_id: uuid.UUID
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class ClusterInputFingerprint:
    """Snapshot of clustering inputs taken before embedding/LLM I/O (C1, W-02)."""

    canonical_url: str
    title: str
    content_hash: str | None
    extraction_status: str
    input_hash: str


@dataclass(frozen=True, slots=True)
class ClusterItemOutcome:
    """Result of executing one cluster_item job atomically."""

    metric_status: str  # "ok" | "skipped"
    metric_outcome: str | None = None  # None | "degraded_url_only" | "borderline_deferred"
    lease_lost: bool = False
    cluster_id: uuid.UUID | None = None
    match_reason: str | None = None
    match_similarity: float | None = None
    embed_latency_ms: int = 0
    embed_succeeded: bool = False
    chat_succeeded: bool = False
    degraded_semantic: bool = False
    borderline_deferred: bool = False
    rerun_enqueued: bool = False


@dataclass(frozen=True, slots=True)
class ClusterBackfillResult:
    """Summary returned by smartrss cluster backfill (1e §6.4)."""

    eligible_count: int
    enqueued_count: int
    already_active_count: int


@dataclass(frozen=True, slots=True)
class ReEmbedResult:
    """Summary returned by smartrss cluster re-embed (1e §6.4, J-12)."""

    model_name: str
    dimensions: int | None
    scanned_count: int
    embedded_count: int
    skipped_fresh_count: int
    recluster_enqueued_count: int
    failed_count: int


async def record_worker_embed_outage(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    error: str,
) -> None:
    """Persist worker-owned embed_unavailable_since / embed_last_error without sync events."""
    async with session_factory() as session:
        await execute_synced(
            session,
            sa.update(AppSettings)
            .where(AppSettings.id == 1)
            .values(
                embed_unavailable_since=sa.func.coalesce(
                    AppSettings.embed_unavailable_since, sa.func.now()
                ),
                embed_last_error=error[:300],
            ),
            lambda _res: [],
        )
        await session.commit()


async def clear_worker_embed_outage(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Clear worker-owned embed outage columns when embedding recovers."""
    async with session_factory() as session:
        await execute_synced(
            session,
            sa.update(AppSettings)
            .where(AppSettings.id == 1, AppSettings.embed_unavailable_since.is_not(None))
            .values(embed_unavailable_since=None, embed_last_error=None),
            lambda _res: [],
        )
        await session.commit()


async def recompute_cluster_metadata(
    session: AsyncSession,
    cluster_id: uuid.UUID,
    db_now: datetime,
    *,
    cluster_row: Cluster | None = None,
) -> SyncEvent | None:
    """Recompute cluster summary fields and return Q-5 transition SyncEvent if needed.

    Caller MUST already hold a FOR UPDATE lock on cluster_id (lock order: items -> clusters).
    """
    cluster = cluster_row if cluster_row is not None else await session.get(Cluster, cluster_id)
    if cluster is None:
        return None

    prev_count = cluster.item_count
    prev_deleted_at = cluster.deleted_at
    prev_synced = prev_count >= 2 and prev_deleted_at is None
    prev_synced_tuple = (
        cluster.representative_item_id,
        cluster.title,
        cluster.max_relevance_tier,
        cluster.last_seen_at,
        cluster.item_count,
    )

    rows = (
        await session.execute(
            sa.select(
                Item.id,
                Item.title,
                Item.fetched_at,
                Item.extraction_status,
                ItemEnrichment.status.label("enrichment_status"),
                ItemEnrichment.relevance_tier,
                ItemEnrichment.research_context,
            )
            .outerjoin(
                ItemEnrichment,
                sa.and_(
                    ItemEnrichment.item_id == Item.id,
                    ItemEnrichment.is_current.is_(True),
                ),
            )
            .where(Item.cluster_id == cluster_id)
        )
    ).all()

    if not rows:
        cluster.item_count = 0
        cluster.representative_item_id = None
        cluster.max_relevance_tier = None
        cluster.deleted_at = db_now
        cluster.updated_at = db_now
        if prev_synced:
            return SyncEvent("cluster", cluster_id, "delete")
        return None

    member_infos = [
        ClusterMemberInfo(
            id=row.id,
            title=row.title,
            fetched_at=row.fetched_at,
            extraction_status=row.extraction_status,
            enrichment_status=row.enrichment_status,
            relevance_tier=row.relevance_tier,
            has_research_context=bool(row.research_context and row.research_context.strip()),
        )
        for row in rows
    ]
    rep = select_cluster_representative(member_infos)
    new_count = len(member_infos)
    new_first_seen = min(m.fetched_at for m in member_infos)
    new_last_seen = max(m.fetched_at for m in member_infos)
    enriched_tiers = [
        m.relevance_tier
        for m in member_infos
        if m.enrichment_status in ENRICHED_STATUSES and m.relevance_tier is not None
    ]
    new_max_tier = max(enriched_tiers) if enriched_tiers else None
    new_title = rep.title
    new_rep_id = rep.id

    changed = (
        cluster.representative_item_id != new_rep_id
        or cluster.title != new_title
        or cluster.max_relevance_tier != new_max_tier
        or cluster.first_seen_at != new_first_seen
        or cluster.last_seen_at != new_last_seen
        or cluster.item_count != new_count
        or cluster.deleted_at is not None
    )
    if changed:
        cluster.representative_item_id = new_rep_id
        cluster.title = new_title
        cluster.max_relevance_tier = new_max_tier
        cluster.first_seen_at = new_first_seen
        cluster.last_seen_at = new_last_seen
        cluster.item_count = new_count
        cluster.deleted_at = None
        cluster.updated_at = db_now

    new_synced = new_count >= 2
    if prev_synced and not new_synced:
        return SyncEvent("cluster", cluster_id, "delete")
    if new_synced:
        new_synced_tuple = (new_rep_id, new_title, new_max_tier, new_last_seen, new_count)
        if not prev_synced or new_synced_tuple != prev_synced_tuple:
            return SyncEvent("cluster", cluster_id, "upsert")
    return None


async def _find_exact_url_candidate_cluster(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    feed_id: uuid.UUID,
    canonical_url: str,
    item_fetched_at: datetime,
    current_cluster_id: uuid.UUID | None,
    window_hours: int,
) -> uuid.UUID | None:
    """Find best cross-feed exact canonical-URL candidate cluster within symmetric window (§5.2)."""
    sql = sa.text(
        """
        SELECT o.cluster_id
        FROM items o
        JOIN clusters c ON c.id = o.cluster_id
        LEFT JOIN item_enrichments ie
          ON ie.item_id = o.id AND ie.is_current = TRUE
        WHERE o.id != :item_id
          AND o.canonical_url = :canonical_url
          AND o.feed_id != :feed_id
          AND o.cluster_id IS NOT NULL
          AND c.deleted_at IS NULL
          AND (c.item_count < :max_cluster_size OR o.cluster_id = CAST(:current_cluster_id AS uuid))
          AND o.fetched_at BETWEEN :item_fetched_at - make_interval(hours => :window_hours)
                               AND :item_fetched_at + make_interval(hours => :window_hours)
          AND NOT EXISTS (
              SELECT 1 FROM cluster_exclusions ce
              WHERE ce.item_id = :item_id AND ce.excluded_cluster_id = o.cluster_id
          )
          AND (
              CAST(:current_cluster_id AS uuid) IS NULL
              OR NOT EXISTS (
                  SELECT 1
                  FROM items m
                  JOIN cluster_exclusions ce ON ce.item_id = m.id
                  WHERE m.cluster_id = o.cluster_id
                    AND ce.excluded_cluster_id = CAST(:current_cluster_id AS uuid)
              )
          )
        ORDER BY
            CASE WHEN ie.status = 'completed' THEN 1 ELSE 0 END DESC,
            CASE WHEN ie.inherited_from_item_id IS NULL THEN 1 ELSE 0 END DESC,
            o.fetched_at ASC,
            o.id ASC
        LIMIT 1
        """
    )
    row = (
        await session.execute(
            sql,
            {
                "item_id": item_id,
                "canonical_url": canonical_url,
                "feed_id": feed_id,
                "item_fetched_at": item_fetched_at,
                "current_cluster_id": current_cluster_id,
                "window_hours": window_hours,
                "max_cluster_size": MAX_AUTO_CLUSTER_SIZE,
            },
        )
    ).one_or_none()
    return row[0] if row is not None else None


async def _find_best_semantic_candidate(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    item_fetched_at: datetime,
    current_cluster_id: uuid.UUID | None,
    model_name: str,
    dimensions: int,
    query_vector: list[float],
    window_hours: int,
    max_span_hours: int,
) -> tuple[ClusterCandidate, float, uuid.UUID | None] | None:
    """Run exact window-scoped pgvector scan + anti-snowball representative verification (§5.4)."""
    query_literal = format_pgvector_literal(query_vector)
    sql = sa.text(
        """
        SELECT
            o.cluster_id,
            c.first_seen_at,
            c.representative_item_id,
            (1.0 - (ie.embedding <=> CAST(:query_vec AS vector)))::float8 AS sim
        FROM items o
        JOIN item_embeddings ie
          ON ie.item_id = o.id
         AND ie.model_name = :model_name
         AND ie.dimensions = :dimensions
        JOIN clusters c
          ON c.id = o.cluster_id
        WHERE o.id != :item_id
          AND o.cluster_id IS NOT NULL
          AND c.deleted_at IS NULL
          AND (c.item_count < :max_cluster_size OR o.cluster_id = CAST(:current_cluster_id AS uuid))
          AND o.fetched_at BETWEEN :item_fetched_at - make_interval(hours => :window_hours)
                               AND :item_fetched_at + make_interval(hours => :window_hours)
          AND c.first_seen_at >= :item_fetched_at - make_interval(hours => :max_span_hours)
          AND NOT EXISTS (
              SELECT 1 FROM cluster_exclusions ce
              WHERE ce.item_id = :item_id AND ce.excluded_cluster_id = o.cluster_id
          )
          AND (
              CAST(:current_cluster_id AS uuid) IS NULL
              OR NOT EXISTS (
                  SELECT 1
                  FROM items m
                  JOIN cluster_exclusions ce ON ce.item_id = m.id
                  WHERE m.cluster_id = o.cluster_id
                    AND ce.excluded_cluster_id = CAST(:current_cluster_id AS uuid)
              )
          )
        ORDER BY ie.embedding <=> CAST(:query_vec AS vector) ASC
        LIMIT 10
        """
    )
    rows = (
        await session.execute(
            sql,
            {
                "query_vec": query_literal,
                "model_name": model_name,
                "dimensions": dimensions,
                "item_id": item_id,
                "item_fetched_at": item_fetched_at,
                "current_cluster_id": current_cluster_id,
                "window_hours": window_hours,
                "max_span_hours": max_span_hours,
                "max_cluster_size": MAX_AUTO_CLUSTER_SIZE,
            },
        )
    ).all()
    if not rows:
        return None

    # Group top-10 matches by cluster_id
    by_cluster: dict[uuid.UUID, tuple[datetime, uuid.UUID | None, float]] = {}
    for row in rows:
        cid: uuid.UUID = row[0]
        first_seen_at: datetime = row[1]
        rep_id: uuid.UUID | None = row[2]
        sim_val = max(-1.0, min(1.0, float(row[3])))
        existing = by_cluster.get(cid)
        if existing is None or sim_val > existing[2]:
            by_cluster[cid] = (first_seen_at, rep_id, sim_val)

    # Batch-load representative embeddings for anti-snowball verification
    rep_ids = list({info[1] for info in by_cluster.values() if info[1] is not None})
    rep_vectors: dict[uuid.UUID, list[float]] = {}
    if rep_ids:
        rep_rows = (
            await session.execute(
                sa.select(ItemEmbedding.item_id, ItemEmbedding.embedding).where(
                    ItemEmbedding.item_id
                    == sa.any_(sa.cast(rep_ids, sa.ARRAY(postgresql.UUID(as_uuid=True)))),
                    ItemEmbedding.model_name == model_name,
                    ItemEmbedding.dimensions == dimensions,
                )
            )
        ).all()
        for rid, emb in rep_rows:
            if isinstance(emb, list):
                rep_vectors[rid] = emb

    candidates: list[ClusterCandidate] = []
    rep_id_by_cluster: dict[uuid.UUID, uuid.UUID | None] = {}
    for cid, (first_seen_at, rep_id, sim_best) in by_cluster.items():
        rep_vec = rep_vectors.get(rep_id) if rep_id is not None else None
        sim_rep = (
            cosine_similarity(query_vector, rep_vec)
            if rep_vec is not None and len(rep_vec) == dimensions
            else None
        )
        candidates.append(
            ClusterCandidate(
                cluster_id=cid,
                first_seen_at=first_seen_at,
                sim_best=sim_best,
                sim_rep=sim_rep,
            )
        )
        rep_id_by_cluster[cid] = rep_id

    picked = pick_best_semantic_candidate(candidates)
    if picked is None:
        return None
    best_cand, eff_sim = picked
    return best_cand, eff_sim, rep_id_by_cluster.get(best_cand.cluster_id)


async def _upsert_item_embedding(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    model_name: str,
    dimensions: int,
    input_kind: str,
    input_hash: str,
    vector: list[float],
) -> None:
    """Persist a validated unit-normalized embedding vector idempotently (internal table)."""
    stmt = (
        postgresql.insert(ItemEmbedding)
        .values(
            item_id=item_id,
            model_name=model_name,
            dimensions=dimensions,
            input_kind=input_kind,
            input_hash=input_hash,
            embedding=vector,
        )
        .on_conflict_do_update(
            index_elements=[ItemEmbedding.item_id, ItemEmbedding.model_name],
            set_={
                "dimensions": dimensions,
                "input_kind": input_kind,
                "input_hash": input_hash,
                "embedding": vector,
                "created_at": sa.func.now(),
            },
        )
    )
    await session.execute(stmt)


async def _is_cluster_exclusion_clear(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    current_cluster_id: uuid.UUID | None,
    target_cluster_id: uuid.UUID,
) -> bool:
    """Re-verify bi-directional cluster_exclusions under FOR UPDATE lock in Step 3."""
    sql = sa.text(
        """
        SELECT EXISTS (
            SELECT 1 FROM cluster_exclusions ce
            WHERE ce.item_id = :item_id AND ce.excluded_cluster_id = :target_cluster_id
        ) OR (
            CAST(:current_cluster_id AS uuid) IS NOT NULL
            AND EXISTS (
                SELECT 1
                FROM items m
                JOIN cluster_exclusions ce ON ce.item_id = m.id
                WHERE m.cluster_id = :target_cluster_id
                  AND ce.excluded_cluster_id = CAST(:current_cluster_id AS uuid)
            )
        )
        """
    )
    excluded: Any = (
        await session.execute(
            sql,
            {
                "item_id": item_id,
                "current_cluster_id": current_cluster_id,
                "target_cluster_id": target_cluster_id,
            },
        )
    ).scalar_one()
    return not bool(excluded)


def _item_excerpt_for_borderline(
    extracted_text: str | None,
    raw_summary: str | None,
    *,
    extraction_status: str = "ok",
) -> str:
    if extraction_status == "ok" and extracted_text and extracted_text.strip():
        return extracted_text.strip()[:1200]
    return strip_html_to_plain_text(raw_summary)[:1200]


async def run_cluster_item(
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    job: Job,
    worker_id: str,
    claimed_attempt: int,
    queue_wait_ms: int,
    started_monotonic: float,
    settings: Settings | None = None,
    embed_breaker: BreakerLike | None = None,
    chat_breaker: BreakerLike | None = None,
    probe_verified_healthy: bool = False,
    on_before_lock_clusters: Callable[[], Awaitable[None]] | None = None,
    on_before_lock_jobs: Callable[[], Awaitable[None]] | None = None,
    effective_llm_config: EffectiveLLMConfig | None = None,
) -> ClusterItemOutcome:
    """Execute one cluster_item job: read -> lock-free embed/confirm -> atomic write (1e §6.3)."""
    from smartrss.worker.llm_slot import (
        LLMCircuitBreaker,
        load_effective_llm_config,
        record_worker_llm_outage,
    )

    cfg = settings or get_settings()
    assert job.item_id is not None
    item_id = job.item_id
    payload = job.payload or {}
    is_backfill = bool(payload.get("is_backfill", False))
    chain_enrich = bool(payload.get("chain_enrich", True))
    force_enrich = bool(payload.get("force_enrich", False))
    detach_stale_cluster = bool(payload.get("detach_stale_cluster", False))
    embed_model = cfg.llm_embed_model.strip()
    active_embed_breaker = embed_breaker if embed_breaker is not None else LLMCircuitBreaker()
    active_chat_breaker = chat_breaker if chat_breaker is not None else LLMCircuitBreaker()

    # Step 1: Short read transaction before any I/O
    async with session_factory() as session:
        item_feed = (
            await session.execute(
                sa.select(Item, Feed).join(Feed, Feed.id == Item.feed_id).where(Item.id == item_id)
            )
        ).one_or_none()
        app_settings = await session.get(AppSettings, 1)
        existing_emb = (
            await session.get(ItemEmbedding, (item_id, embed_model))
            if (item_feed is not None and embed_model)
            else None
        )

        if item_feed is None:
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            completed, _ = await complete_job_with_payload(
                session,
                job_id=job.id,
                job_type=job.job_type,
                worker_id=worker_id,
                claimed_attempt=claimed_attempt,
                queue_wait_ms=queue_wait_ms,
                duration_ms=duration_ms,
                metric_status="skipped",
                feed_id=job.feed_id,
                item_id=item_id,
                run_id=job.run_id,
            )
            await session.commit()
            return ClusterItemOutcome(metric_status="skipped", lease_lost=not completed)

        item_row, _feed_row = item_feed
        clustering_enabled = app_settings.clustering_enabled if app_settings is not None else True
        window_hours = app_settings.cluster_window_hours if app_settings is not None else 72
        max_span_hours = app_settings.cluster_max_span_hours if app_settings is not None else 168
        borderline_llm_enabled = (
            app_settings.cluster_borderline_llm_enabled if app_settings is not None else True
        )
        model_thresholds_overrides = (
            dict(app_settings.cluster_model_thresholds)
            if app_settings is not None and isinstance(app_settings.cluster_model_thresholds, dict)
            else {}
        )

        embed_text, input_kind, input_hash = build_embedding_input(
            item_row.title,
            item_row.extracted_text,
            item_row.raw_summary,
            embed_model,
            extraction_status=item_row.extraction_status,
        )
        step1_fingerprint = ClusterInputFingerprint(
            canonical_url=item_row.canonical_url,
            title=item_row.title,
            content_hash=item_row.content_hash,
            extraction_status=item_row.extraction_status,
            input_hash=input_hash,
        )

        exact_url_cluster_id: uuid.UUID | None = None
        if clustering_enabled and is_dedupable_canonical_url(item_row.canonical_url):
            exact_url_cluster_id = await _find_exact_url_candidate_cluster(
                session,
                item_id=item_id,
                feed_id=item_row.feed_id,
                canonical_url=item_row.canonical_url,
                item_fetched_at=item_row.fetched_at,
                current_cluster_id=item_row.cluster_id,
                window_hours=window_hours,
            )

        item_title = item_row.title
        item_extracted_text = item_row.extracted_text
        item_extraction_status = item_row.extraction_status
        item_raw_summary = item_row.raw_summary
        item_fetched_at = item_row.fetched_at
        item_current_cluster_id = item_row.cluster_id
        item_current_match_reason = item_row.cluster_match_reason
        item_current_match_similarity = item_row.cluster_match_similarity
        reusable_vector: list[float] | None = None
        reusable_dims: int | None = None
        if (
            existing_emb is not None
            and existing_emb.input_hash == input_hash
            and existing_emb.input_kind == input_kind
            and isinstance(existing_emb.embedding, list)
            and len(existing_emb.embedding) == existing_emb.dimensions
        ):
            reusable_vector = list(existing_emb.embedding)
            reusable_dims = existing_emb.dimensions

    # Step 2: Lock-free I/O (embed + immediate standalone persist + semantic scan + borderline LLM)
    target_cluster_id: uuid.UUID | None = exact_url_cluster_id
    match_reason: str = "exact_url" if exact_url_cluster_id is not None else "singleton"
    match_similarity: float | None = 1.0 if exact_url_cluster_id is not None else None
    preserve_provenance = False
    degraded_semantic = False
    poison_embed_item = False
    borderline_deferred = False
    embed_succeeded = False
    chat_succeeded = False
    embed_prompt_tokens: int | None = None
    embed_latency_ms = 0
    used_model_name: str | None = None

    if exact_url_cluster_id is None and clustering_enabled and cfg.embed_configured:
        query_vector: list[float] | None = None
        query_dims: int | None = None

        if active_embed_breaker.is_open:
            degraded_semantic = True
        elif reusable_vector is not None and reusable_dims is not None:
            query_vector = reusable_vector
            query_dims = reusable_dims
            used_model_name = embed_model
        else:
            embed_res = None
            try:
                embed_res = await llm_adapter.embed([embed_text], model=embed_model)
            except LLMUnavailableError as exc:
                # X-01 / X-01-F1: Attribute an embedding failure to one item ONLY when the real
                # embed() execution path succeeds right now for a known-good canary input with the
                # same client, runtime, and model (never trust shallow /api/tags probes, L7/L10).
                if active_embed_breaker.half_open or probe_verified_healthy:
                    canary_text = f"{resolve_embedding_template(embed_model).prefix}ok"
                    canary_ok = False
                    try:
                        await llm_adapter.embed([canary_text], model=embed_model)
                        canary_ok = True
                    except Exception:
                        canary_ok = False

                    if canary_ok:
                        # Real embed path works for canary; retry item once to rule out 1-shot blip
                        try:
                            embed_res = await llm_adapter.embed([embed_text], model=embed_model)
                        except LLMUnavailableError as retry_exc:
                            poison_embed_item = True
                            active_embed_breaker.record_success()
                            logger.warning(
                                "cluster_item_poison_embed_skipped",
                                extra={
                                    "item_id": str(item_id),
                                    "error": str(retry_exc)[:300],
                                },
                            )
                    else:
                        active_embed_breaker.record_outage(
                            reason="embed_unavailable", error=str(exc)
                        )
                        await record_worker_embed_outage(session_factory, error=str(exc))
                        degraded_semantic = True
                else:
                    active_embed_breaker.record_outage(reason="embed_unavailable", error=str(exc))
                    await record_worker_embed_outage(session_factory, error=str(exc))
                    degraded_semantic = True
            except (
                LLMUnconfiguredError,
                LLMModelNotFoundError,
                LLMAuthError,
                LLMConfigOverflowError,
            ) as exc:
                reason = (
                    "embed_unconfigured"
                    if isinstance(exc, LLMUnconfiguredError)
                    else (
                        "embed_model_missing"
                        if isinstance(exc, LLMModelNotFoundError)
                        else (
                            "embed_auth_failed"
                            if isinstance(exc, LLMAuthError)
                            else "embed_unavailable"
                        )
                    )
                )
                active_embed_breaker.record_outage(reason=reason, error=str(exc))
                if reason != "embed_unconfigured":
                    await record_worker_embed_outage(session_factory, error=str(exc))
                degraded_semantic = True
            except LLMClientError as exc:
                if active_embed_breaker.check_client_error_escalation(
                    signature=exc.signature, item_id=item_id
                ):
                    active_embed_breaker.record_outage(reason="embed_client_error", error=str(exc))
                    await record_worker_embed_outage(session_factory, error=str(exc))
                    degraded_semantic = True
                else:
                    raise

            if embed_res is not None:
                embed_succeeded = True
                embed_prompt_tokens = embed_res.prompt_tokens
                embed_latency_ms = embed_res.latency_ms
                used_model_name = embed_res.model_name
                query_vector = embed_res.vectors[0]
                query_dims = embed_res.dimensions
                active_embed_breaker.record_success()
                # Immediately persist item_embeddings before borderline confirmation (J-04)
                async with session_factory() as emb_session:
                    await _upsert_item_embedding(
                        emb_session,
                        item_id=item_id,
                        model_name=embed_res.model_name,
                        dimensions=embed_res.dimensions,
                        input_kind=input_kind,
                        input_hash=input_hash,
                        vector=query_vector,
                    )
                    await emb_session.commit()

        if not degraded_semantic and query_vector is not None and query_dims is not None:
            async with session_factory() as scan_session:
                best_sem = await _find_best_semantic_candidate(
                    scan_session,
                    item_id=item_id,
                    item_fetched_at=item_fetched_at,
                    current_cluster_id=item_current_cluster_id,
                    model_name=embed_model,
                    dimensions=query_dims,
                    query_vector=query_vector,
                    window_hours=window_hours,
                    max_span_hours=max_span_hours,
                )

            if best_sem is not None:
                best_cand, eff_sim, rep_item_id = best_sem
                thresholds = resolve_model_thresholds(embed_model, model_thresholds_overrides)
                if best_cand.cluster_id == item_current_cluster_id:
                    # X-09 / X-09-F1: Best candidate is already the item's own cluster; never
                    # confirm against self under LOCK_LLM_SLOT. Preserve existing provenance when
                    # below auto_merge_threshold or when the item was explicitly user_split,
                    # UNLESS detach_stale_cluster is set (Y-05 boilerplate repair: low similarity
                    # must detach from a stale multi-item cluster).
                    if (
                        eff_sim >= thresholds.auto_merge_threshold
                        and item_current_match_reason != "user_split"
                    ):
                        target_cluster_id = item_current_cluster_id
                        match_reason = "embedding_auto"
                        match_similarity = round(eff_sim, 6)
                    elif not detach_stale_cluster:
                        target_cluster_id = item_current_cluster_id
                        preserve_provenance = True
                        match_reason = item_current_match_reason or "singleton"
                        match_similarity = item_current_match_similarity
                elif eff_sim >= thresholds.auto_merge_threshold:
                    target_cluster_id = best_cand.cluster_id
                    match_reason = "embedding_auto"
                    match_similarity = round(eff_sim, 6)
                elif (
                    eff_sim >= thresholds.borderline_threshold
                    and borderline_llm_enabled
                    and llm_adapter.configured
                ):
                    if active_chat_breaker.is_open:
                        borderline_deferred = True
                    else:
                        async with session_factory() as rep_session:
                            rep_item = (
                                await rep_session.get(Item, rep_item_id)
                                if rep_item_id is not None
                                else None
                            )
                            eff_llm_cfg = (
                                effective_llm_config
                                if effective_llm_config is not None
                                else await load_effective_llm_config(
                                    rep_session,
                                    cfg,
                                    server_n_ctx=getattr(llm_adapter, "server_n_ctx", None),
                                )
                            )
                        if rep_item is not None:
                            try:
                                confirm_res = await llm_adapter.confirm_same_story(
                                    title_a=item_title,
                                    excerpt_a=_item_excerpt_for_borderline(
                                        item_extracted_text,
                                        item_raw_summary,
                                        extraction_status=item_extraction_status,
                                    ),
                                    title_b=rep_item.title,
                                    excerpt_b=_item_excerpt_for_borderline(
                                        rep_item.extracted_text,
                                        rep_item.raw_summary,
                                        extraction_status=rep_item.extraction_status,
                                    ),
                                    model=eff_llm_cfg.chat_model,
                                    num_ctx=eff_llm_cfg.num_ctx,
                                    thinking_mode=eff_llm_cfg.thinking_mode,
                                )
                            except (
                                LLMUnconfiguredError,
                                LLMUnavailableError,
                                LLMModelNotFoundError,
                                LLMAuthError,
                                LLMConfigOverflowError,
                            ) as exc:
                                chat_reason = (
                                    "llm_unconfigured"
                                    if isinstance(exc, LLMUnconfiguredError)
                                    else (
                                        "model_missing"
                                        if isinstance(exc, LLMModelNotFoundError)
                                        else (
                                            "auth_failed"
                                            if isinstance(exc, LLMAuthError)
                                            else "llm_unavailable"
                                        )
                                    )
                                )
                                active_chat_breaker.record_outage(
                                    reason=chat_reason, error=str(exc)
                                )
                                if chat_reason != "llm_unconfigured":
                                    await record_worker_llm_outage(session_factory, error=str(exc))
                                borderline_deferred = True
                            except LLMClientError as exc:
                                if active_chat_breaker.check_client_error_escalation(
                                    signature=exc.signature, item_id=item_id
                                ):
                                    active_chat_breaker.record_outage(
                                        reason="client_error", error=str(exc)
                                    )
                                    await record_worker_llm_outage(session_factory, error=str(exc))
                                    borderline_deferred = True
                                else:
                                    logger.warning(
                                        "borderline_confirm_client_error_conservative_decline",
                                        extra={"item_id": str(item_id), "error": str(exc)[:200]},
                                    )
                            else:
                                chat_succeeded = True
                                active_chat_breaker.record_success()
                                logger.info(
                                    "borderline_cluster_decision",
                                    extra={
                                        "item_id": str(item_id),
                                        "candidate_cluster_id": str(best_cand.cluster_id),
                                        "effective_similarity": round(eff_sim, 4),
                                        "same_story": confirm_res.same_story,
                                        "reason": confirm_res.reason,
                                        "fallback": confirm_res.fallback,
                                    },
                                )
                                if confirm_res.same_story:
                                    target_cluster_id = best_cand.cluster_id
                                    match_reason = "embedding_llm_confirmed"
                                    match_similarity = round(eff_sim, 6)

    duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
    metric_outcome: str | None = (
        "degraded_url_only"
        if degraded_semantic
        else ("borderline_deferred" if borderline_deferred else None)
    )

    # Step 3: Atomic lease-fenced write tx (items -> clusters -> jobs -> app_settings -> sync_state)
    rerun_enqueued = False
    final_cluster_id: uuid.UUID | None = None
    async with session_factory() as session:
        # Step A1: Lock Item FIRST (C10)
        locked_item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()

        db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()

        if on_before_lock_clusters is not None:
            await on_before_lock_clusters()

        # Step A2: Lock affected Clusters in strict id ASC order BEFORE jobs (C10)
        locked_clusters: dict[uuid.UUID, Cluster] = {}
        if locked_item is not None:
            cluster_ids_to_lock = sorted(
                {cid for cid in (locked_item.cluster_id, target_cluster_id) if cid is not None}
            )
            if cluster_ids_to_lock:
                c_rows = (
                    (
                        await session.execute(
                            sa.select(Cluster)
                            .where(Cluster.id.in_(cluster_ids_to_lock))
                            .order_by(Cluster.id.asc())
                            .with_for_update()
                        )
                    )
                    .scalars()
                    .all()
                )
                locked_clusters = {c.id: c for c in c_rows}

        if on_before_lock_jobs is not None:
            await on_before_lock_jobs()

        # Step B: Lease-fenced complete_job_with_payload
        completed, completed_payload = await complete_job_with_payload(
            session,
            job_id=job.id,
            job_type=job.job_type,
            worker_id=worker_id,
            claimed_attempt=claimed_attempt,
            queue_wait_ms=queue_wait_ms,
            duration_ms=duration_ms,
            metric_status="ok" if locked_item is not None else "skipped",
            metric_outcome=metric_outcome if locked_item is not None else None,
            feed_id=job.feed_id,
            item_id=item_id,
            run_id=job.run_id,
            model_name=used_model_name,
            prompt_tokens=embed_prompt_tokens,
        )
        if not completed:
            await session.rollback()
            return ClusterItemOutcome(
                metric_status="ok",
                metric_outcome=metric_outcome,
                lease_lost=True,
                embed_latency_ms=embed_latency_ms,
                embed_succeeded=embed_succeeded,
                chat_succeeded=chat_succeeded,
                degraded_semantic=degraded_semantic,
                borderline_deferred=borderline_deferred,
            )

        if locked_item is None:
            await session.commit()
            return ClusterItemOutcome(
                metric_status="skipped",
                embed_latency_ms=embed_latency_ms,
                embed_succeeded=embed_succeeded,
                chat_succeeded=chat_succeeded,
            )

        sync_events: list[SyncEvent] = []
        old_cluster_id = locked_item.cluster_id

        # Re-verify target_cluster under lock (existence, non-deleted, size cap, exclusions)
        effective_target_id: uuid.UUID | None = target_cluster_id
        if effective_target_id is not None:
            target_row = locked_clusters.get(effective_target_id)
            target_valid = (
                target_row is not None
                and target_row.deleted_at is None
                and (
                    effective_target_id == old_cluster_id
                    or target_row.item_count < MAX_AUTO_CLUSTER_SIZE
                )
            )
            if target_valid and effective_target_id != old_cluster_id:
                target_valid = await _is_cluster_exclusion_clear(
                    session,
                    item_id=item_id,
                    current_cluster_id=old_cluster_id,
                    target_cluster_id=effective_target_id,
                )
            if not target_valid:
                effective_target_id = None
                match_reason = "singleton"
                match_similarity = None

        if effective_target_id is not None:
            if old_cluster_id == effective_target_id:
                # Already in target cluster: refresh metadata if needed, preserve cluster_id
                ev = await recompute_cluster_metadata(
                    session,
                    effective_target_id,
                    db_now,
                    cluster_row=locked_clusters.get(effective_target_id),
                )
                if ev is not None:
                    sync_events.append(ev)
                final_cluster_id = effective_target_id
            else:
                # Single-item move policy (J-11): propagate exclusions if old_cluster was singleton
                if old_cluster_id is not None:
                    other_count = int(
                        (
                            await session.execute(
                                sa.select(sa.func.count())
                                .select_from(Item)
                                .where(Item.cluster_id == old_cluster_id, Item.id != item_id)
                            )
                        ).scalar_one()
                    )
                    if other_count == 0:
                        await session.execute(
                            sa.text(
                                """
                                INSERT INTO cluster_exclusions (item_id, excluded_cluster_id)
                                SELECT ce.item_id, CAST(:target_cid AS uuid)
                                FROM cluster_exclusions ce
                                WHERE ce.excluded_cluster_id = :old_cid
                                ON CONFLICT DO NOTHING
                                """
                            ),
                            {"old_cid": old_cluster_id, "target_cid": effective_target_id},
                        )

                locked_item.cluster_id = effective_target_id
                locked_item.updated_at = db_now
                sync_events.append(SyncEvent("item", item_id, "upsert"))
                await session.flush()

                if old_cluster_id is not None:
                    old_ev = await recompute_cluster_metadata(
                        session,
                        old_cluster_id,
                        db_now,
                        cluster_row=locked_clusters.get(old_cluster_id),
                    )
                    if old_ev is not None:
                        sync_events.append(old_ev)

                tgt_ev = await recompute_cluster_metadata(
                    session,
                    effective_target_id,
                    db_now,
                    cluster_row=locked_clusters.get(effective_target_id),
                )
                if tgt_ev is not None:
                    sync_events.append(tgt_ev)
                final_cluster_id = effective_target_id
        else:
            # No match: create singleton cluster if item currently has no cluster, OR detach from
            # a multi-item cluster when detach_stale_cluster is set (Y-05 boilerplate repair).
            old_cluster_row = locked_clusters.get(old_cluster_id) if old_cluster_id else None
            should_detach = (
                detach_stale_cluster
                and old_cluster_id is not None
                and old_cluster_row is not None
                and old_cluster_row.item_count >= 2
            )
            if old_cluster_id is None or should_detach:
                cur_enr = (
                    await session.execute(
                        sa.select(ItemEnrichment.relevance_tier).where(
                            ItemEnrichment.item_id == item_id,
                            ItemEnrichment.is_current.is_(True),
                            ItemEnrichment.status.in_(ENRICHED_STATUSES),
                        )
                    )
                ).scalar_one_or_none()
                new_cid = uuid.uuid4()
                session.add(
                    Cluster(
                        id=new_cid,
                        representative_item_id=item_id,
                        title=locked_item.title,
                        max_relevance_tier=cur_enr,
                        first_seen_at=locked_item.fetched_at,
                        last_seen_at=locked_item.fetched_at,
                        item_count=1,
                        updated_at=db_now,
                    )
                )
                await session.flush()
                locked_item.cluster_id = new_cid
                locked_item.updated_at = db_now
                sync_events.append(SyncEvent("item", item_id, "upsert"))
                if should_detach and old_cluster_id is not None:
                    await session.flush()
                    old_ev = await recompute_cluster_metadata(
                        session,
                        old_cluster_id,
                        db_now,
                        cluster_row=old_cluster_row,
                    )
                    if old_ev is not None:
                        sync_events.append(old_ev)
                final_cluster_id = new_cid
            else:
                final_cluster_id = old_cluster_id

        # Update server-only provenance & semantic_pending_reason (never triggers sync by itself)
        if not (
            (preserve_provenance and final_cluster_id == old_cluster_id)
            or (
                match_reason == "singleton"
                and locked_item.cluster_match_reason == "user_split"
                and final_cluster_id == old_cluster_id
            )
        ):
            locked_item.cluster_match_reason = match_reason
            locked_item.cluster_match_similarity = match_similarity
            locked_item.cluster_matched_at = db_now
        locked_item.semantic_pending_reason = (
            "embed_outage"
            if degraded_semantic
            else ("chat_outage" if borderline_deferred else None)
        )

        # Chain mini_research or enrich_item for active feeds & unread items (F-04, F-05, Y-05)
        cur_feed = await session.get(Feed, locked_item.feed_id)
        if (
            chain_enrich
            and cur_feed is not None
            and cur_feed.status == "active"
            and (locked_item.state == "unread" or force_enrich)
        ):
            from smartrss.worker.stages.mini_research import chain_research_or_enrich

            await chain_research_or_enrich(
                session,
                item=locked_item,
                feed=cur_feed,
                priority=30 if force_enrich else (90 if is_backfill else 50),
                run_id=job.run_id,
                is_backfill=is_backfill,
                force_enrich=force_enrich,
                bump_existing=True,
            )

        # Stale-input / rerun_requested check (W-02, C1)
        _, _, cur_input_hash = build_embedding_input(
            locked_item.title,
            locked_item.extracted_text,
            locked_item.raw_summary,
            embed_model,
            extraction_status=locked_item.extraction_status,
        )
        fingerprint_changed = (
            locked_item.canonical_url != step1_fingerprint.canonical_url
            or locked_item.title != step1_fingerprint.title
            or locked_item.content_hash != step1_fingerprint.content_hash
            or locked_item.extraction_status != step1_fingerprint.extraction_status
            or cur_input_hash != step1_fingerprint.input_hash
        )
        rerun_requested = bool((completed_payload or {}).get("rerun_requested"))
        if fingerprint_changed or rerun_requested:
            raw_rerun_prio = (completed_payload or {}).get("rerun_priority")
            rerun_prio = min(int(raw_rerun_prio), 50) if isinstance(raw_rerun_prio, int) else 50
            rerun_payload: dict[str, Any] = {"is_backfill": False, "chain_enrich": chain_enrich}
            if force_enrich:
                rerun_payload["force_enrich"] = True
            if detach_stale_cluster:
                rerun_payload["detach_stale_cluster"] = True
            await enqueue_job(
                session,
                job_type="cluster_item",
                dedupe_key=f"item:{item_id}",
                feed_id=locked_item.feed_id,
                item_id=item_id,
                run_id=job.run_id,
                priority=rerun_prio,
                max_attempts=DEFAULT_CLUSTER_MAX_ATTEMPTS,
                payload=rerun_payload,
                bump_existing=True,
            )
            rerun_enqueued = True

        # Clear worker-owned outage markers on respective call success (internal columns only)
        if embed_succeeded or poison_embed_item:
            await execute_synced(
                session,
                sa.update(AppSettings)
                .where(AppSettings.id == 1, AppSettings.embed_unavailable_since.is_not(None))
                .values(embed_unavailable_since=None, embed_last_error=None),
                lambda _res: [],
            )
        if chat_succeeded:
            await execute_synced(
                session,
                sa.update(AppSettings)
                .where(AppSettings.id == 1, AppSettings.llm_unavailable_since.is_not(None))
                .values(llm_unavailable_since=None, llm_last_error=None),
                lambda _res: [],
            )

        if sync_events:
            await sync_log.record(session, sync_events)
        await session.commit()

    return ClusterItemOutcome(
        metric_status="ok",
        metric_outcome=metric_outcome,
        lease_lost=False,
        cluster_id=final_cluster_id,
        match_reason=match_reason,
        match_similarity=match_similarity,
        embed_latency_ms=embed_latency_ms,
        embed_succeeded=embed_succeeded,
        chat_succeeded=chat_succeeded,
        degraded_semantic=degraded_semantic,
        borderline_deferred=borderline_deferred,
        rerun_enqueued=rerun_enqueued,
    )


async def handle_reaped_cluster_dead_letter(
    session_factory: async_sessionmaker[AsyncSession],
    item_id: uuid.UUID,
    error_message: str,
    payload: dict[str, Any] | None = None,
) -> None:
    """Shared production reaper callback for dead-lettered cluster_item jobs (X-03, X-03-F1)."""
    pl = payload or {}
    await mark_cluster_item_failed(
        session_factory,
        item_id,
        error_message=error_message,
        chain_enrich=bool(pl.get("chain_enrich", True)),
        is_backfill=bool(pl.get("is_backfill", False)),
    )


async def mark_cluster_item_failed(
    session_factory: async_sessionmaker[AsyncSession],
    item_id: uuid.UUID,
    *,
    error_message: str,
    chain_enrich: bool = True,
    is_backfill: bool = False,
    run_id: uuid.UUID | None = None,
    on_before_lock_clusters: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Dead-letter hook for cluster_item: assign cluster, clear pending & chain (X-03)."""
    logger.warning(
        "cluster_item_dead_lettered",
        extra={"item_id": str(item_id), "error": error_message[:300]},
    )
    async with session_factory() as session:
        # Strict global lock order: items -> clusters -> jobs -> sync_state (C10, X-03)
        locked_item = (
            await session.execute(sa.select(Item).where(Item.id == item_id).with_for_update())
        ).scalar_one_or_none()
        if locked_item is None:
            return

        db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
        sync_events: list[SyncEvent] = []

        # Clear pending reason so a permanently un-embeddable poison item never loops in recovery
        locked_item.semantic_pending_reason = None

        # X-03: Every item leaving cluster_item must belong to a non-deleted cluster so later
        # cross-feed duplicates can match via exact_url and backfill won't re-select it forever.
        if locked_item.cluster_id is None:
            settings_row = await session.get(AppSettings, 1)
            window_hours = (
                int(settings_row.cluster_window_hours) if settings_row is not None else 72
            )
            exact_target_id: uuid.UUID | None = None
            if is_dedupable_canonical_url(locked_item.canonical_url):
                exact_target_id = await _find_exact_url_candidate_cluster(
                    session,
                    item_id=item_id,
                    feed_id=locked_item.feed_id,
                    canonical_url=locked_item.canonical_url,
                    item_fetched_at=locked_item.fetched_at,
                    current_cluster_id=None,
                    window_hours=window_hours,
                )

            if on_before_lock_clusters is not None:
                await on_before_lock_clusters()

            assigned_target: Cluster | None = None
            if exact_target_id is not None:
                cand_cluster = (
                    await session.execute(
                        sa.select(Cluster).where(Cluster.id == exact_target_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if (
                    cand_cluster is not None
                    and cand_cluster.deleted_at is None
                    and cand_cluster.item_count < MAX_AUTO_CLUSTER_SIZE
                    and await _is_cluster_exclusion_clear(
                        session,
                        item_id=item_id,
                        current_cluster_id=None,
                        target_cluster_id=cand_cluster.id,
                    )
                ):
                    assigned_target = cand_cluster

            if assigned_target is not None:
                locked_item.cluster_id = assigned_target.id
                locked_item.cluster_match_reason = "exact_url"
                locked_item.cluster_match_similarity = 1.0
                locked_item.cluster_matched_at = db_now
                locked_item.updated_at = db_now
                sync_events.append(SyncEvent("item", item_id, "upsert"))
                await session.flush()
                c_ev = await recompute_cluster_metadata(
                    session, assigned_target.id, db_now, cluster_row=assigned_target
                )
                if c_ev is not None:
                    sync_events.append(c_ev)
            else:
                cur_enr_tier = (
                    await session.execute(
                        sa.select(ItemEnrichment.relevance_tier).where(
                            ItemEnrichment.item_id == item_id,
                            ItemEnrichment.is_current.is_(True),
                            ItemEnrichment.status.in_(ENRICHED_STATUSES),
                        )
                    )
                ).scalar_one_or_none()
                new_cid = uuid.uuid4()
                session.add(
                    Cluster(
                        id=new_cid,
                        representative_item_id=item_id,
                        title=locked_item.title,
                        max_relevance_tier=cur_enr_tier,
                        first_seen_at=locked_item.fetched_at,
                        last_seen_at=locked_item.fetched_at,
                        item_count=1,
                        updated_at=db_now,
                    )
                )
                await session.flush()
                locked_item.cluster_id = new_cid
                locked_item.cluster_match_reason = "singleton"
                locked_item.cluster_match_similarity = None
                locked_item.cluster_matched_at = db_now
                locked_item.updated_at = db_now
                sync_events.append(SyncEvent("item", item_id, "upsert"))
        elif on_before_lock_clusters is not None:
            await on_before_lock_clusters()

        cur_feed = await session.get(Feed, locked_item.feed_id)
        if (
            chain_enrich
            and locked_item.state == "unread"
            and cur_feed is not None
            and cur_feed.status == "active"
        ):
            from smartrss.worker.stages.mini_research import chain_research_or_enrich

            await chain_research_or_enrich(
                session,
                item=locked_item,
                feed=cur_feed,
                priority=90 if is_backfill else 50,
                run_id=run_id,
                is_backfill=is_backfill,
                force_enrich=False,
                bump_existing=True,
            )
        if sync_events:
            await sync_log.record(session, sync_events)
        await session.commit()


async def enqueue_semantic_recovery_chunk(
    session: AsyncSession,
    *,
    eligible_reasons: Sequence[str],
    limit: int = SEMANTIC_RECOVERY_BATCH_SIZE,
    feed_id: uuid.UUID | None = None,
) -> int:
    """Steady-state chunked sweep for semantic_pending_reason rows (1e §6.2, J-03-F1).

    Only enqueues a chunk when no active priority <= 90 cluster_item job is queued/running.
    """
    reasons = [r for r in eligible_reasons if r in ("embed_outage", "chat_outage")]
    if not reasons or limit <= 0:
        return 0

    active_conds: list[Any] = [
        Job.job_type == "cluster_item",
        Job.status.in_(("queued", "running")),
        Job.priority <= 90,
    ]
    if feed_id is not None:
        active_conds.append(Job.feed_id == feed_id)

    active_count = int(
        (
            await session.execute(sa.select(sa.func.count()).select_from(Job).where(*active_conds))
        ).scalar_one()
    )
    if active_count > 0:
        return 0

    sql = sa.text(
        """
        SELECT i.id, i.feed_id
        FROM items i
        WHERE i.semantic_pending_reason = ANY(CAST(:reasons AS text[]))
          AND (CAST(:feed_id AS uuid) IS NULL OR i.feed_id = CAST(:feed_id AS uuid))
          AND NOT EXISTS (
              SELECT 1 FROM jobs j
              WHERE j.job_type = 'cluster_item'
                AND j.dedupe_key = 'item:' || i.id::text
                AND j.status IN ('queued', 'running')
          )
        ORDER BY i.fetched_at ASC, i.id ASC
        LIMIT :limit
        """
    )
    rows = (
        await session.execute(
            sql,
            {"reasons": reasons, "feed_id": feed_id, "limit": int(limit)},
        )
    ).all()
    if not rows:
        return 0

    enqueued = 0
    for row in rows:
        item_id: uuid.UUID = row[0]
        item_feed_id: uuid.UUID = row[1]
        job_id = await enqueue_job(
            session,
            job_type="cluster_item",
            dedupe_key=f"item:{item_id}",
            feed_id=item_feed_id,
            item_id=item_id,
            priority=SEMANTIC_RECOVERY_PRIORITY,
            max_attempts=DEFAULT_CLUSTER_MAX_ATTEMPTS,
            payload={"is_backfill": True, "chain_enrich": False, "source": "semantic_recovery"},
            bump_existing=False,
        )
        if job_id is not None:
            enqueued += 1
    return enqueued


async def backfill_unclustered_items(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    scope: str = "working-set",
    since_days: int | None = 14,
    semantic_pending: bool = False,
    include_all_age: bool = False,
    limit: int | None = None,
) -> ClusterBackfillResult:
    """Idempotently enqueue priority-90 cluster_item jobs without touching enrichments (Q-4)."""
    if scope not in ("working-set", "unread", "all"):
        raise ValueError(f"Unsupported backfill scope: {scope!r}")

    eligible_count = 0
    enqueued_count = 0
    already_active_count = 0
    last_fetched_at: datetime | None = None
    last_id: uuid.UUID | None = None

    while True:
        remaining = (limit - eligible_count) if limit is not None else BACKFILL_CHUNK_SIZE
        if remaining <= 0:
            break
        chunk_limit = min(BACKFILL_CHUNK_SIZE, remaining)

        async with session_factory() as session:
            db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
            conds: list[Any] = [Item.extraction_status != "pending"]

            if semantic_pending:
                conds.append(Item.semantic_pending_reason.is_not(None))
                if not include_all_age and since_days is not None:
                    conds.append(Item.fetched_at >= db_now - timedelta(days=since_days))
            else:
                conds.append(Item.cluster_id.is_(None))
                if scope == "working-set":
                    eff_days = since_days if since_days is not None else 14
                    cutoff = db_now - timedelta(days=eff_days)
                    conds.append(
                        sa.or_(
                            Item.state == "unread",
                            Item.is_starred.is_(True),
                            sa.and_(Item.state == "read", Item.fetched_at >= cutoff),
                        )
                    )
                elif scope == "unread":
                    conds.append(Item.state == "unread")
                    if not include_all_age and since_days is not None:
                        conds.append(Item.fetched_at >= db_now - timedelta(days=since_days))
                else:  # scope == "all"
                    if not include_all_age and since_days is not None:
                        conds.append(Item.fetched_at >= db_now - timedelta(days=since_days))

            if last_fetched_at is not None and last_id is not None:
                conds.append(
                    sa.or_(
                        Item.fetched_at > last_fetched_at,
                        sa.and_(Item.fetched_at == last_fetched_at, Item.id > last_id),
                    )
                )

            rows = (
                await session.execute(
                    sa.select(Item.id, Item.feed_id, Item.fetched_at)
                    .where(*conds)
                    .order_by(Item.fetched_at.asc(), Item.id.asc())
                    .limit(chunk_limit)
                )
            ).all()
            if not rows:
                break

            for item_id, feed_id, _fetched_at in rows:
                eligible_count += 1
                job_id = await enqueue_job(
                    session,
                    job_type="cluster_item",
                    dedupe_key=f"item:{item_id}",
                    feed_id=feed_id,
                    item_id=item_id,
                    priority=90,
                    max_attempts=DEFAULT_CLUSTER_MAX_ATTEMPTS,
                    payload={
                        "is_backfill": True,
                        "chain_enrich": False,
                        "source": "semantic_pending_backfill"
                        if semantic_pending
                        else "cluster_backfill",
                    },
                    bump_existing=False,
                )
                if job_id is not None:
                    enqueued_count += 1
                else:
                    already_active_count += 1

            await session.commit()
            last_fetched_at = rows[-1][2]
            last_id = rows[-1][0]

    return ClusterBackfillResult(
        eligible_count=eligible_count,
        enqueued_count=enqueued_count,
        already_active_count=already_active_count,
    )


async def re_embed_items(
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    llm_adapter: LLMAdapter,
    *,
    model_name: str | None = None,
    since_days: int | None = 30,
    include_all: bool = False,
    recluster: bool = False,
    wait_slot_seconds: float = 30.0,
    settings: Settings | None = None,
) -> ReEmbedResult:
    """Batch re-embed items for a target model under per-batch LOCK_LLM_SLOT (1e §6.4, J-12)."""
    cfg = settings or get_settings()
    target_model = (model_name if model_name is not None else cfg.llm_embed_model).strip()
    if not target_model:
        raise ValueError("Target embedding model name must be non-empty")

    health = await llm_adapter.check_embed_health(force=True, model=target_model)
    if health.status != "ok":
        raise RuntimeError(
            f"Embedding model '{target_model}' is not ready (status={health.status}: "
            f"{health.error or 'unreachable'})"
        )

    batch_size = max(1, cfg.llm_embed_batch_size)
    scanned_count = 0
    embedded_count = 0
    skipped_fresh_count = 0
    recluster_enqueued_count = 0
    failed_count = 0
    dimensions: int | None = None

    last_fetched_at: datetime | None = None
    last_id: uuid.UUID | None = None

    while True:
        async with session_factory() as session:
            db_now: datetime = (await session.execute(sa.select(sa.func.now()))).scalar_one()
            conds: list[Any] = [Item.extraction_status != "pending"]
            if not include_all and since_days is not None:
                conds.append(Item.fetched_at >= db_now - timedelta(days=since_days))
            if last_fetched_at is not None and last_id is not None:
                conds.append(
                    sa.or_(
                        Item.fetched_at > last_fetched_at,
                        sa.and_(Item.fetched_at == last_fetched_at, Item.id > last_id),
                    )
                )

            rows = (
                await session.execute(
                    sa.select(
                        Item.id,
                        Item.feed_id,
                        Item.fetched_at,
                        Item.title,
                        Item.extracted_text,
                        Item.extraction_status,
                        Item.raw_summary,
                        ItemEmbedding.input_kind,
                        ItemEmbedding.input_hash,
                        ItemEmbedding.dimensions,
                    )
                    .outerjoin(
                        ItemEmbedding,
                        sa.and_(
                            ItemEmbedding.item_id == Item.id,
                            ItemEmbedding.model_name == target_model,
                        ),
                    )
                    .where(*conds)
                    .order_by(Item.fetched_at.asc(), Item.id.asc())
                    .limit(BACKFILL_CHUNK_SIZE)
                )
            ).all()

        if not rows:
            break

        to_embed: list[tuple[uuid.UUID, str, str, str]] = []
        chunk_item_pairs: list[tuple[uuid.UUID, uuid.UUID]] = []
        for row in rows:
            scanned_count += 1
            chunk_item_pairs.append((row.id, row.feed_id))
            embed_text, input_kind, input_hash = build_embedding_input(
                row.title,
                row.extracted_text,
                row.raw_summary,
                target_model,
                extraction_status=row.extraction_status,
            )
            if row.input_kind == input_kind and row.input_hash == input_hash:
                skipped_fresh_count += 1
                if dimensions is None and row.dimensions is not None:
                    dimensions = int(row.dimensions)
            else:
                to_embed.append((row.id, embed_text, input_kind, input_hash))

        # Embed pending items in batches with LOCK_LLM_SLOT & automatic halving on oversize (J-12)
        idx = 0
        cur_batch_size = batch_size
        while idx < len(to_embed):
            sub = to_embed[idx : idx + cur_batch_size]
            deadline = time.monotonic() + max(0.0, wait_slot_seconds)
            embed_res = None
            oversized = False
            while True:
                async with advisory_session_lock(engine, LOCK_LLM_SLOT) as locked:
                    if not locked:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out waiting {wait_slot_seconds}s for LOCK_LLM_SLOT"
                            )
                        await asyncio.sleep(0.25)
                        continue
                    try:
                        embed_res = await llm_adapter.embed(
                            [entry[1] for entry in sub],
                            model=target_model,
                        )
                    except LLMResponseTooLargeError:
                        if cur_batch_size > 1:
                            cur_batch_size = max(1, cur_batch_size // 2)
                            oversized = True
                            break
                        failed_count += 1
                        embed_res = None
                    break

            if oversized:
                continue

            if embed_res is not None:
                dimensions = embed_res.dimensions
                async with session_factory() as write_session:
                    for (iid, _text, ikind, ihash), vec in zip(sub, embed_res.vectors, strict=True):
                        await _upsert_item_embedding(
                            write_session,
                            item_id=iid,
                            model_name=embed_res.model_name,
                            dimensions=embed_res.dimensions,
                            input_kind=ikind,
                            input_hash=ihash,
                            vector=vec,
                        )
                    await write_session.commit()
                embedded_count += len(sub)

            idx += len(sub)

        if recluster and chunk_item_pairs:
            async with session_factory() as rc_session:
                for iid, fid in chunk_item_pairs:
                    job_id = await enqueue_job(
                        rc_session,
                        job_type="cluster_item",
                        dedupe_key=f"item:{iid}",
                        feed_id=fid,
                        item_id=iid,
                        priority=90,
                        max_attempts=DEFAULT_CLUSTER_MAX_ATTEMPTS,
                        payload={
                            "is_backfill": True,
                            "chain_enrich": False,
                            "recluster": True,
                            "source": "re_embed",
                        },
                        bump_existing=False,
                    )
                    if job_id is not None:
                        recluster_enqueued_count += 1
                await rc_session.commit()

        last_fetched_at = rows[-1].fetched_at
        last_id = rows[-1].id

    return ReEmbedResult(
        model_name=target_model,
        dimensions=dimensions,
        scanned_count=scanned_count,
        embedded_count=embedded_count,
        skipped_fresh_count=skipped_fresh_count,
        recluster_enqueued_count=recluster_enqueued_count,
        failed_count=failed_count,
    )
