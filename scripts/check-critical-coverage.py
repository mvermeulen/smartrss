#!/usr/bin/env python3
"""Enforce >= 90% branch+line coverage on every critical core module (1a §12, 1b §10.1, I-08)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

CRITICAL_MODULES: tuple[str, ...] = (
    # Milestone 1a
    "src/smartrss/db/sync_log.py",
    "src/smartrss/security/safe_http.py",
    "src/smartrss/security/auth.py",
    "src/smartrss/security/middleware.py",
    "src/smartrss/domain/url_canon.py",
    "src/smartrss/domain/backoff.py",
    "src/smartrss/domain/expiration.py",
    "src/smartrss/extract/client.py",
    "src/smartrss/jobs/queue.py",
    "src/smartrss/jobs/locks.py",
    "src/smartrss/worker/stages/poll_feed.py",
    "src/smartrss/worker/stages/expire_items.py",
    # Milestone 1b
    "src/smartrss/domain/sync_merge.py",
    "src/smartrss/domain/fts_text.py",
    "src/smartrss/sync/service.py",
    "src/smartrss/search/fts.py",
    # Milestone 1d-ops
    "src/smartrss/feeds/service.py",
    # Milestone 1d
    "src/smartrss/llm/adapter.py",
    "src/smartrss/llm/schema.py",
    "src/smartrss/llm/prompts.py",
    "src/smartrss/llm/scheduling.py",
    "src/smartrss/worker/llm_slot.py",
    "src/smartrss/worker/stages/enrich_item.py",
    "src/smartrss/worker/stages/extract_content.py",
    # Milestone 1e
    "src/smartrss/domain/clustering.py",
    "src/smartrss/worker/stages/cluster_item.py",
    # Milestone 1f
    "src/smartrss/domain/research.py",
    "src/smartrss/worker/stages/mini_research.py",
    # Milestone 1g
    "src/smartrss/domain/feedback.py",
    "src/smartrss/domain/evaluation.py",
    "src/smartrss/feedback/service.py",
    "src/smartrss/llm/eval_runner.py",
    # Milestone 1h
    "src/smartrss/domain/digest.py",
    "src/smartrss/extract/html_ops.py",
    "src/smartrss/feeds/discovery.py",
    "src/smartrss/worker/stages/enrich_digest_entry.py",
    # Milestone 1i
    "src/smartrss/domain/audio.py",
    "src/smartrss/domain/audio_config.py",
    "src/smartrss/domain/audio_transcript.py",
    "src/smartrss/extract/audio_ops.py",
    "src/smartrss/audio/cache.py",
    "src/smartrss/audio/transcriber.py",
    "src/smartrss/worker/stages/fetch_audio.py",
    "src/smartrss/worker/stages/transcribe_audio.py",
    # Milestone 1k
    "src/smartrss/domain/llm_catalog.py",
    "src/smartrss/domain/llm_config.py",
    "src/smartrss/llm/config_service.py",
    # Milestone 1l
    "src/smartrss/domain/bakeoff.py",
    "src/smartrss/llm/bakeoff_runner.py",
    "src/smartrss/llm/hhem_client.py",
    "src/smartrss/llm/judge_runner.py",
    "src/smartrss/worker/stages/shadow_enrich_item.py",
    "src/smartrss/api/routes/eval.py",
)

MIN_CRITICAL_PCT = 90.0


def main() -> int:
    cov_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("backend/coverage.json")
    if not cov_path.is_file():
        print(f"ERROR: Coverage JSON not found at {cov_path}", file=sys.stderr)
        return 1

    data = json.loads(cov_path.read_text(encoding="utf-8"))
    files = data.get("files", {})

    failures: list[str] = []
    print(f"Critical module coverage gate (>= {MIN_CRITICAL_PCT:.0f}%):")
    for mod in CRITICAL_MODULES:
        entry = files.get(mod)
        if entry is None:
            failures.append(f"  MISSING {mod}")
            continue
        pct = float(entry["summary"]["percent_covered"])
        marker = "OK  " if pct >= MIN_CRITICAL_PCT else "FAIL"
        print(f"  [{marker}] {mod:<46} {pct:6.2f}%")
        if pct < MIN_CRITICAL_PCT:
            failures.append(f"{mod}: {pct:.2f}% < {MIN_CRITICAL_PCT:.0f}%")

    if failures:
        print("\nCritical module coverage gate FAILED:", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print("All critical core modules meet the >= 90% coverage gate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
