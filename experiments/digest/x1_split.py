"""X-1: deterministic splitting of digest items, compared with hand counts.

Usage (repo root): backend/.venv/bin/python -I experiments/digest/x1_split.py
Reads data/digest_items.json; writes out/x1_entries.json and out/x1_summary.md.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from digest_split import split_item  # noqa: E402


def main() -> None:
    items = json.loads((HERE / "data" / "digest_items.json").read_text())
    truth = json.loads((HERE / "ground_truth.json").read_text())["items"]
    out_dir = HERE / "out"
    out_dir.mkdir(exist_ok=True)

    results = []
    rows = []
    for item in items:
        strategy, entries = split_item(item)
        editorial = [e for e in entries if not e["sponsored"]]
        linked = [e for e in editorial if e["links"]]
        n_links = len({link["url"] for e in editorial for link in e["links"]})
        gt_key = next((k for k in truth if item["title"].startswith(k)), None)
        gt = truth.get(gt_key) if gt_key else None
        results.append(
            {
                "id": item["id"],
                "feed": item["feed_title"],
                "title": item["title"],
                "published_at": item["published_at"],
                "strategy": strategy,
                "raw_summary_chars": len(item["raw_summary"] or ""),
                "stored_links": len(item["extracted_links"] or []),
                "entries": entries,
            }
        )
        rows.append(
            (
                item["feed_title"],
                item["title"][:48],
                strategy,
                len(item["raw_summary"] or ""),
                len(editorial),
                len(linked),
                len(entries) - len(editorial),
                n_links,
                len(item["extracted_links"] or []),
                gt,
            )
        )

    (out_dir / "x1_entries.json").write_text(json.dumps(results, indent=1, ensure_ascii=False))

    lines = [
        "| Feed | Item | Strategy | Feed HTML chars | Entries | With links | Sponsor flagged | Editorial links | Stored links (cap 30) | Hand count | Δ |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    abs_err = 0
    scored = 0
    exact = 0
    for feed, title, strat, chars, n, n_linked, n_sp, n_links, stored, gt in rows:
        if gt is not None:
            delta = n - gt["entries"]
            abs_err += abs(delta)
            scored += 1
            exact += delta == 0
            gt_txt, d_txt = str(gt["entries"]), f"{delta:+d}"
        else:
            gt_txt, d_txt = "—", ""
        lines.append(
            f"| {feed} | {title} | {strat} | {chars} | {n} | {n_linked} | {n_sp} | {n_links} | {stored} | {gt_txt} | {d_txt} |"
        )
    total_gt = sum(truth[k]["entries"] for k in truth)
    lines.append("")
    lines.append(
        f"Scored items: {scored}; exact count matches: {exact}; "
        f"sum |Δ| = {abs_err} over {total_gt} hand-counted entries."
    )
    summary = "\n".join(lines)
    (out_dir / "x1_summary.md").write_text(summary + "\n")
    print(summary)


if __name__ == "__main__":
    main()
