"""X-L0: objective bake-off of chat models on a frozen sample of recent articles.

Throwaway experiment for docs/investigations/2026-12-05-llm-model-selection-and-evaluation.md.
Runs INSIDE the worker container (production prompts, adapter, DB), zero DB writes.
Holds LOCK_LLM_SLOT for the whole run (production enrichment pauses).

  docker compose exec -T worker python - --models A,B --n 50 < experiments/llm/xl0_bakeoff.py \
      > experiments/llm/out/xl0.json

Progress goes to stderr; the JSON report goes to stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import UTC, datetime

import sqlalchemy as sa

from smartrss.config import get_settings
from smartrss.db.models import InterestProfile, PromptConfig
from smartrss.db.engine import build_engine, build_sessionmaker
from smartrss.domain.evaluation import (
    MAX_EVAL_EXTRACTED_CHARS,
    MAX_EVAL_RAW_SUMMARY_CHARS,
    EvalCase,
    EvalResearchSource,
)
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.eval_runner import (
    _acquire_llm_slot_with_wait,
    _call_adapter_with_overflow_recovery,
)

SAMPLE_SQL = sa.text(
    """
    WITH cand AS (
        SELECT i.id, i.feed_id, f.title AS feed_title, f.curation_instructions,
               i.title, i.author, i.raw_url, i.canonical_url, i.cluster_id, i.published_at,
               i.extraction_status,
               left(i.extracted_text, :max_extracted) AS extracted_text,
               left(i.raw_summary, :max_raw) AS raw_summary,
               e.tldr AS base_tldr, e.takeaways AS base_takeaways, e.relevance_tier AS base_tier,
               e.depth_type AS base_depth, e.model_name AS base_model,
               e.completion_tokens AS base_completion_tokens,
               row_number() OVER (PARTITION BY i.feed_id ORDER BY md5(i.id::text)) AS rn
        FROM items i
        JOIN feeds f ON f.id = i.feed_id
        JOIN item_enrichments e ON e.item_id = i.id AND e.is_current AND e.status = 'completed'
        WHERE f.content_kind = 'article'
          AND i.fetched_at >= now() - make_interval(days => :days)
          AND (length(coalesce(i.extracted_text, '')) >= 1500
               OR length(coalesce(i.raw_summary, '')) >= 400)
    )
    SELECT * FROM cand WHERE rn <= :per_feed ORDER BY md5(id::text) LIMIT :n
    """
)


def log(msg: str) -> None:
    print(f"[{datetime.now(UTC):%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


async def load(session, n: int, days: int, per_feed: int):
    rows = (
        await session.execute(
            SAMPLE_SQL,
            {"max_extracted": MAX_EVAL_EXTRACTED_CHARS, "max_raw": MAX_EVAL_RAW_SUMMARY_CHARS,
             "days": days, "per_feed": per_feed, "n": n},
        )
    ).all()
    ids = [r.id for r in rows]
    research: dict = {}
    if ids:
        rs = (
            await session.execute(
                sa.text(
                    """SELECT item_id, source_url, source_type, title, page_count, extracted_excerpt
                       FROM research_sources
                       WHERE item_id = ANY(:ids) AND entry_id IS NULL AND fetch_status = 'ok'
                         AND extracted_excerpt IS NOT NULL
                       ORDER BY hop_depth, created_at, id"""
                ),
                {"ids": ids},
            )
        ).all()
        for r in rs:
            if (r.extracted_excerpt or "").strip():
                research.setdefault(r.item_id, []).append(
                    EvalResearchSource(source_url=r.source_url, source_type=r.source_type,
                                       title=r.title, page_count=r.page_count,
                                       excerpt=r.extracted_excerpt.strip()))
    now = datetime.now(UTC)
    cases, baselines = [], {}
    for r in rows:
        cases.append(EvalCase(
            item_id=r.id, feed_id=r.feed_id, feed_title=r.feed_title, title=r.title,
            author=r.author, raw_url=r.raw_url, canonical_url=r.canonical_url,
            cluster_id=r.cluster_id, published_at=r.published_at,
            extraction_status=r.extraction_status, extracted_text=r.extracted_text,
            raw_summary=r.raw_summary, research_sources=research.get(r.id, []),
            feed_curation_instructions=r.curation_instructions or "",
            label="thumbs_up",  # placeholder: X-L0 does not use labels
            feedback_effective_ts=now))
        baselines[str(r.id)] = {
            "model": r.base_model, "tier": r.base_tier, "depth": r.base_depth,
            "tldr": r.base_tldr, "takeaways": r.base_takeaways,
            "completion_tokens": r.base_completion_tokens}
    return cases, baselines


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", required=True)
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--per-feed", type=int, default=3)
    ap.add_argument("--lock-wait", type=float, default=900)
    args = ap.parse_args()
    models = [m.strip() for m in args.models.split(",") if m.strip()]

    cfg = get_settings()
    engine = build_engine(cfg.database_url)
    factory = build_sessionmaker(engine)
    async with factory() as s:
        cases, baselines = await load(s, args.n, args.days, args.per_feed)
        prompts = {p.name: p for p in (await s.execute(
            sa.select(PromptConfig).where(PromptConfig.is_active.is_(True)))).scalars()}
        prof = (await s.execute(sa.select(InterestProfile).where(
            InterestProfile.is_active.is_(True)))).scalar_one_or_none()
    from smartrss.llm.prompts import (DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE,
                                      DEFAULT_ENRICHMENT_USER_TEMPLATE)
    sys_t = prompts["enrichment_system"].template_text if "enrichment_system" in prompts \
        else DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE
    usr_t = prompts["enrichment_user"].template_text if "enrichment_user" in prompts \
        else DEFAULT_ENRICHMENT_USER_TEMPLATE
    prof_md = prof.profile_markdown if prof else ""
    log(f"{len(cases)} cases from {len({c.feed_id for c in cases})} feeds; models={models}; "
        f"num_ctx={cfg.llm_num_ctx} max_out={cfg.llm_max_output_tokens}")

    report = {"started_at": datetime.now(UTC).isoformat(), "num_ctx": cfg.llm_num_ctx,
              "max_output_tokens": cfg.llm_max_output_tokens, "n_cases": len(cases),
              "cases": [{"item_id": str(c.item_id), "feed": c.feed_title, "title": c.title,
                         "extracted_chars": len(c.extracted_text or ""),
                         "baseline": baselines[str(c.item_id)]} for c in cases],
              "runs": {}}
    async with _acquire_llm_slot_with_wait(engine, wait_seconds=args.lock_wait) as got:
        if not got:
            log("could not acquire LLM slot"); sys.exit(3)
        log("LLM slot acquired (production enrichment paused)")
        async with LLMAdapter(cfg) as adapter:
            for model in models:
                # Warm-up: measure load time separately from per-item latency.
                t0 = time.monotonic()
                try:
                    await _call_adapter_with_overflow_recovery(
                        adapter, case=cases[0], model_name=model, system_template=sys_t,
                        user_template=usr_t, interest_profile_markdown=prof_md,
                        feed_curation_instructions=cases[0].feed_curation_instructions,
                        active_feed_notes=[], calibration_items=[],
                        max_output_tokens=cfg.llm_max_output_tokens)
                    warm = None
                except Exception as exc:  # noqa: BLE001
                    warm = f"{type(exc).__name__}: {exc}"[:300]
                load_s = round(time.monotonic() - t0, 1)
                log(f"{model}: warm-up {load_s}s {warm or 'ok'}")
                results = []
                for i, c in enumerate(cases, 1):
                    t0 = time.monotonic()
                    rec = {"item_id": str(c.item_id)}
                    try:
                        built, res = await _call_adapter_with_overflow_recovery(
                            adapter, case=c, model_name=model, system_template=sys_t,
                            user_template=usr_t, interest_profile_markdown=prof_md,
                            feed_curation_instructions=c.feed_curation_instructions,
                            active_feed_notes=[], calibration_items=[],
                            max_output_tokens=cfg.llm_max_output_tokens)
                        o, m = res.output, res.metrics
                        rec.update({
                            "tier": o.relevance_tier, "depth": o.depth_type, "tldr": o.tldr,
                            "takeaways": o.takeaways, "rationale": o.relevance_rationale,
                            "research_context": o.research_context,
                            "tags": [t.slug for t in res.tags],
                            "latency_ms": m.total_latency_ms, "prompt_eval_ms": m.prompt_eval_ms,
                            "generation_ms": m.generation_ms, "prompt_tokens": m.prompt_tokens,
                            "completion_tokens": m.completion_tokens,
                            "tokens_per_sec": m.tokens_per_sec, "parse_retries": m.parse_retries,
                            "prompt_truncated": built.prompt_truncated
                            if hasattr(built, "prompt_truncated") else None,
                            "error": None})
                    except Exception as exc:  # noqa: BLE001
                        rec.update({"error": f"{type(exc).__name__}: {exc}"[:500],
                                    "latency_ms": int((time.monotonic() - t0) * 1000)})
                    results.append(rec)
                    log(f"{model} {i}/{len(cases)} tier={rec.get('tier')} "
                        f"{rec.get('latency_ms')}ms ct={rec.get('completion_tokens')} "
                        f"{'ERR ' + rec['error'][:80] if rec['error'] else ''}")
                report["runs"][model] = {"warmup_s": load_s, "warmup_error": warm,
                                         "results": results}
    await engine.dispose()
    report["finished_at"] = datetime.now(UTC).isoformat()
    print(json.dumps(report, indent=1, default=str))


asyncio.run(main())
