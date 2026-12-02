"""X-3: how much of each digest is already covered by the owner's other feeds?

Usage (repo root):
    backend/.venv/bin/python -I experiments/digest/x3_coverage.py [--since 2026-11-20]

Two signals per digest entry (sponsors excluded):
  * URL match: an entry link's canonical URL equals an item's canonical_url in another feed.
  * Embedding match: the entry ("clustering: " + headline + text, the same nomic template
    `1e` uses) against stored item embeddings from other feeds published or fetched
    between 8 days before and 2 days after the digest.
Writes out/x3_coverage.json, out/x3_summary.md and out/x3_review_sample.md (pairs per
similarity band for a human precision check).
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "backend" / "src"))

from smartrss.domain.url_canon import canonicalize_url  # noqa: E402

DIGEST_FEEDS = {"Last Week in AI", "The Neuron", "TLDR"}
BANDS = ((0.88, 1.01, ">=0.88"), (0.81, 0.88, "0.81-0.88"), (0.75, 0.81, "0.75-0.81"),
         (0.70, 0.75, "0.70-0.75"), (-1, 0.70, "<0.70"))
EMBED_MODEL = "nomic-embed-text:latest"
PREFIX = "clustering: "


def ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def canon(url: str) -> str | None:
    try:
        return canonicalize_url(url)
    except ValueError:
        return None


def unit(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def band(sim: float) -> str:
    return next(label for lo, hi, label in BANDS if lo <= sim < hi)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-11-20")
    ap.add_argument("--base-url", default="http://localhost:11434")
    args = ap.parse_args()
    since = datetime.fromisoformat(args.since + "T00:00:00+00:00")

    digests = [
        d for d in json.loads((HERE / "out" / "x1_entries.json").read_text())
        if d["entries"] and ts(d["published_at"]) and ts(d["published_at"]) >= since
    ]
    all_items = json.loads((HERE / "data" / "all_items.json").read_text())
    embedded = json.loads((HERE / "data" / "embeddings.json").read_text())

    by_url: dict[str, list[dict]] = defaultdict(list)
    for it in all_items:
        c = canon(it["canonical_url"])
        if c:
            by_url[c].append(it)
    pool = []
    for it in embedded:
        pool.append({**it, "vec": unit(json.loads(it["embedding"]))})

    results = []
    with httpx.Client(base_url=args.base_url, timeout=120) as client:
        for d in digests:
            entries = [e for e in d["entries"] if not e["sponsored"]]
            texts = [
                PREFIX + e["headline"] + ("\n\n" + e["gist"] if e.get("gist") else "") for e in entries
            ]
            resp = client.post("/api/embed", json={"model": EMBED_MODEL, "input": texts})
            resp.raise_for_status()
            vecs = [unit(v) for v in resp.json()["embeddings"]]
            d_time = ts(d["published_at"])
            lo, hi = d_time - timedelta(days=8), d_time + timedelta(days=2)
            candidates = [
                p for p in pool
                if p["feed_title"] != d["feed"]
                and any(t and lo <= t <= hi for t in (ts(p["published_at"]), ts(p["fetched_at"])))
            ]
            for e, v in zip(entries, vecs):
                url_hits = []
                for link in e["links"]:
                    c = canon(link["url"])
                    for it in by_url.get(c or "", []):
                        if it["feed_title"] != d["feed"]:
                            url_hits.append({"feed": it["feed_title"], "title": it["title"]})
                best = max(candidates, key=lambda p: dot(v, p["vec"]), default=None)
                sim = dot(v, best["vec"]) if best else -1.0
                results.append({
                    "digest": d["title"], "digest_feed": d["feed"], "headline": e["headline"],
                    "gist": e.get("gist", ""), "url_hits": url_hits,
                    "best_sim": round(sim, 4),
                    "best_feed": best["feed_title"] if best else None,
                    "best_title": best["title"] if best else None,
                    "best_is_digest_feed": bool(best and best["feed_title"] in DIGEST_FEEDS),
                    "pool_size": len(candidates),
                })

    (HERE / "out" / "x3_coverage.json").write_text(json.dumps(results, indent=1, ensure_ascii=False))

    lines = [f"Digests published since {args.since}: {len(digests)}; entries: {len(results)}.", ""]
    per_feed: dict[str, Counter] = defaultdict(Counter)
    for r in results:
        c = per_feed[r["digest_feed"]]
        c["entries"] += 1
        c["url"] += bool(r["url_hits"])
        c[band(r["best_sim"])] += 1
        if r["best_sim"] >= 0.81 and not r["best_is_digest_feed"]:
            c[">=0.81 non-digest"] += 1
    cols = ["entries", "url"] + [b[2] for b in BANDS] + [">=0.81 non-digest"]
    lines.append("| Digest feed | " + " | ".join(cols) + " |")
    lines.append("| :--- |" + " ---: |" * len(cols))
    for feed, c in per_feed.items():
        lines.append(f"| {feed} | " + " | ".join(str(c[k]) for k in cols) + " |")
    url_feeds = Counter(h["feed"] for r in results for h in r["url_hits"][:1])
    best_feeds = Counter(r["best_feed"] for r in results if r["best_sim"] >= 0.81)
    lines += ["", f"URL-match source feeds: {dict(url_feeds.most_common())}",
              f"Embedding >=0.81 source feeds: {dict(best_feeds.most_common(12))}"]
    (HERE / "out" / "x3_summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))

    rng = random.Random(7)
    sample = ["# X-3 review sample (judge: same story? y/n)", ""]
    for lo, hi, label in BANDS[:4]:
        in_band = [r for r in results if lo <= r["best_sim"] < hi]
        sample.append(f"## {label} ({len(in_band)} entries)")
        for r in rng.sample(in_band, min(8, len(in_band))):
            sample.append(f"- {r['best_sim']:.3f} | ENTRY: {r['headline'][:110]}")
            sample.append(f"  - MATCH ({r['best_feed']}): {r['best_title'][:110]}")
        sample.append("")
    (HERE / "out" / "x3_review_sample.md").write_text("\n".join(sample) + "\n")


if __name__ == "__main__":
    main()
