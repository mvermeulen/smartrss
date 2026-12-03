"""X-A5: do show-note timestamps line up with the downloaded audio?

Usage (repo root, after transcribe.py --feed "Last Week in AI" --with-entries):
    backend/.venv/bin/python -I experiments/audio/xa5_drift.py

For every timestamped, non-sponsored digest entry, find where the story starts in
the transcript: the earliest segment within +-300 s of the show-note timestamp
whose text (plus the next segment) contains at least two of the headline's
distinctive words (or the only one, if the headline has one). Reports the delta
per entry, and how many land within +-30 s. Writes out/xa5_drift.json.
"""

from __future__ import annotations

import json
import re
import statistics
from pathlib import Path

HERE = Path(__file__).resolve().parent
STOP = set(
    """a an the and or but of to in on for with from by at as is are was were be been it its this
    that these those new says said say about after over into than more most how why what when who
    will can could would should may might up out not no its it's their they them his her our your
    techcrunch verge wired reuters bloomberg times york post guardian news report reports via""".split()
)
WINDOW = 300.0


def words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9][a-z0-9\-\.]*[a-z0-9]|[a-z0-9]", s.lower().replace("’", "'"))


def keywords(headline: str) -> list[str]:
    head = headline.split(" | ")[0]
    out = []
    for w in words(head):
        if w not in STOP and len(w) >= 4 and w not in out:
            out.append(w)
    return out


def locate(segs: list[dict], t: float, kws: list[str]) -> float | None:
    need = 1 if len(kws) == 1 else 2
    cand = [i for i, s in enumerate(segs) if t - WINDOW <= s["start"] <= t + WINDOW]
    best = None
    for i in cand:
        text = " ".join(segs[j]["text"] for j in range(i, min(i + 2, len(segs)))).lower()
        hits = sum(1 for k in kws if k in text)
        if hits >= need:
            d = segs[i]["start"] - t
            if best is None or abs(d) < abs(best):
                best = d
    return best


def main() -> None:
    items = {i["id"]: i for i in json.loads((HERE / "data" / "podcast_items.json").read_text())}
    rows = []
    for path in sorted((HERE / "out" / "transcripts").glob("*.json")):
        tr = json.loads(path.read_text())
        item = items[tr["item_id"]]
        for e in item["digest_entries"] or []:
            if e["sponsored"] or e.get("timestamp_seconds") is None:
                continue
            kws = keywords(e["headline"])
            d = locate(tr["segments"], float(e["timestamp_seconds"]), kws)
            rows.append(
                {
                    "episode": item["title"][:22],
                    "ts": e["timestamp_seconds"],
                    "headline": e["headline"][:70],
                    "keywords": kws[:6],
                    "delta_s": None if d is None else round(d, 1),
                }
            )
    (HERE / "out" / "xa5_drift.json").write_text(json.dumps(rows, indent=1))
    found = [r["delta_s"] for r in rows if r["delta_s"] is not None]
    by_ep: dict[str, list] = {}
    for r in rows:
        by_ep.setdefault(r["episode"], []).append(r["delta_s"])
    for ep, ds in by_ep.items():
        f = [d for d in ds if d is not None]
        print(
            f"{ep}: entries={len(ds)} located={len(f)} within30={sum(1 for d in f if abs(d) <= 30)} "
            f"median={statistics.median(f) if f else None}"
        )
    print(
        f"ALL: entries={len(rows)} located={len(found)} "
        f"within30={sum(1 for d in found if abs(d) <= 30)} within60={sum(1 for d in found if abs(d) <= 60)} "
        f"median_abs={statistics.median(abs(d) for d in found):.1f}s"
    )
    for r in rows:
        if r["delta_s"] is None or abs(r["delta_s"]) > 30:
            print("  outlier:", r)


if __name__ == "__main__":
    main()
