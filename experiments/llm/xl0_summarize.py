"""Summarise an X-L0 bake-off report (see README.md). Prints markdown tables; writes a side-by-side file."""

from __future__ import annotations

import json
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

URL_RE = re.compile(r"https?://\S+")


def pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    k = max(0, min(len(vals) - 1, round(q * (len(vals) - 1))))
    return vals[k]


def kappa(a: list[int], b: list[int], weighted: bool = True) -> float | None:
    """Cohen's kappa on 1..5 tiers (quadratic-weighted by default)."""
    pairs = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    if len(pairs) < 2:
        return None
    cats = range(1, 6)
    n = len(pairs)
    obs = Counter(pairs)
    ma, mb = Counter(x for x, _ in pairs), Counter(y for _, y in pairs)

    def w(i: int, j: int) -> float:
        return ((i - j) ** 2) / 16 if weighted else (0.0 if i == j else 1.0)

    o = sum(w(i, j) * obs[(i, j)] / n for i in cats for j in cats)
    e = sum(w(i, j) * ma[i] * mb[j] / n / n for i in cats for j in cats)
    return None if e == 0 else round(1 - o / e, 3)


def agreement(a: list[int | None], b: list[int | None]) -> tuple[int, float, float, float | None]:
    pairs = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    if not pairs:
        return 0, 0.0, 0.0, None
    exact = sum(x == y for x, y in pairs) / len(pairs)
    within1 = sum(abs(x - y) <= 1 for x, y in pairs) / len(pairs)
    return len(pairs), round(exact, 2), round(within1, 2), kappa([x for x, _ in pairs], [y for _, y in pairs])


def main() -> None:
    path = Path(sys.argv[1])
    rep = json.loads(path.read_text())
    cases = rep["cases"]
    base_tiers = [c["baseline"]["tier"] for c in cases]
    print(f"cases={rep['n_cases']} num_ctx={rep['num_ctx']} max_out={rep['max_output_tokens']} "
          f"started={rep['started_at']} finished={rep.get('finished_at')}")
    print(f"production model(s) in baseline: {dict(Counter(c['baseline']['model'] for c in cases))}\n")

    print("| Model | OK | Errors | Parse retries | p50 / p95 latency (s) | p50 prefill (s) | p50 gen tok/s | "
          "p50 / p95 completion tokens | TL;DR chars (mean) | Takeaways (mean) | Research ctx | Warm-up (s) |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    tiers_by_model: dict[str, list[int | None]] = {}
    for model, run in rep["runs"].items():
        res = run["results"]
        ok = [r for r in res if not r["error"]]
        tiers_by_model[model] = [r.get("tier") if not r["error"] else None for r in res]
        lat = [r["latency_ms"] / 1000 for r in ok]
        pre = [r["prompt_eval_ms"] / 1000 for r in ok if r.get("prompt_eval_ms")]
        tps = [r["tokens_per_sec"] for r in ok if r.get("tokens_per_sec")]
        ct = [r["completion_tokens"] for r in ok if r.get("completion_tokens")]
        tl = [len(r["tldr"]) for r in ok]
        tk = [len(r["takeaways"]) for r in ok]
        rc = sum(1 for r in ok if r.get("research_context"))
        pr = sum(r.get("parse_retries") or 0 for r in ok)
        print(f"| `{model}` | {len(ok)} | {len(res) - len(ok)} | {pr} | {pct(lat, .5):.1f} / {pct(lat, .95):.1f} | "
              f"{pct(pre, .5) or 0:.1f} | {pct(tps, .5) or 0:.1f} | {pct(ct, .5)} / {pct(ct, .95)} | "
              f"{statistics.mean(tl):.0f} | {statistics.mean(tk):.1f} | {rc} | {run['warmup_s']} |")
    base_ct = [c["baseline"]["completion_tokens"] for c in cases if c["baseline"]["completion_tokens"]]
    print(f"\nProduction (stored) completion tokens p50/p95: {pct(base_ct, .5)} / {pct(base_ct, .95)}")

    print("\n**Tier histograms** (1..5)\n")
    print("| Source | 1 | 2 | 3 | 4 | 5 |\n|---|---|---|---|---|---|")
    for name, tiers in [("production (stored)", base_tiers), *tiers_by_model.items()]:
        h = Counter(t for t in tiers if t is not None)
        print(f"| {name} | " + " | ".join(str(h.get(i, 0)) for i in range(1, 6)) + " |")

    print("\n**Tier agreement** (n, exact, within ±1, quadratic-weighted κ)\n")
    print("| Pair | n | Exact | ±1 | κw |\n|---|---|---|---|---|")
    names = list(tiers_by_model)
    for m in names:
        print(f"| production vs `{m}` | " + " | ".join(map(str, agreement(base_tiers, tiers_by_model[m]))) + " |")
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            print(f"| `{a}` vs `{b}` | " + " | ".join(map(str, agreement(tiers_by_model[a], tiers_by_model[b]))) + " |")

    print("\n**Depth types**\n")
    for model, run in rep["runs"].items():
        print(f"- `{model}`: {dict(Counter(r.get('depth') for r in run['results'] if not r['error']))}")
    print(f"- production: {dict(Counter(c['baseline']['depth'] for c in cases))}")

    print("\n**Errors**\n")
    for model, run in rep["runs"].items():
        for r in run["results"]:
            if r["error"]:
                print(f"- `{model}` {r['item_id']}: {r['error'][:160]}")
        if run.get("warmup_error"):
            print(f"- `{model}` warm-up: {run['warmup_error']}")

    # Side-by-side for reading (models labelled; the blind A/B is a later step).
    out = path.with_name(path.stem + "_side_by_side.md")
    lines = ["# X-L0 side by side\n"]
    by_model = {m: {r["item_id"]: r for r in run["results"]} for m, run in rep["runs"].items()}
    for c in cases:
        lines.append(f"## {c['title']}\n\n*{c['feed']}*, {c['extracted_chars']} chars\n")
        b = c["baseline"]
        lines.append(f"**production** ({b['model']}), tier {b['tier']}: {b['tldr']}\n")
        for m, rs in by_model.items():
            r = rs.get(c["item_id"], {})
            if r.get("error"):
                lines.append(f"**{m}**: ERROR {r['error'][:200]}\n")
                continue
            tk = "".join(f"\n  - {t}" for t in r.get("takeaways", []))
            lines.append(f"**{m}**, tier {r.get('tier')} ({r.get('depth')}): {r.get('tldr')}{tk}\n\n"
                         f"  *Why:* {r.get('rationale')}\n")
    out.write_text("\n".join(lines))
    print(f"\nSide-by-side written to {out}")


if __name__ == "__main__":
    main()
