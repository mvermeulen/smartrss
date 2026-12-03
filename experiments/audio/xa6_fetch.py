"""X-A6: download every podcast enclosure through the production SafeHttpClient.

Usage (repo root):
    backend/.venv/bin/python -I experiments/audio/xa6_fetch.py [--limit N]

Reads data/podcast_items.json (export_data.sh). For each enclosure:
  1. a probe with the client's *default* limits (5 MB, 30 s) to show what the
     existing fetch path does with audio;
  2. a real download with audio-sized limits, allowing audio/* plus the two
     octet-stream spellings seen in production, then sniffing the first bytes
     ourselves (the client only sniffs PDFs today).
Writes the audio to data/audio/<item_id>.<ext> and a per-enclosure record to
out/xa6_fetch.json, plus peak RSS (the client buffers whole bodies in memory).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import resource
import time
from pathlib import Path
from urllib.parse import urlsplit

from smartrss.security.safe_http import SafeHttpClient, SafeHttpError

HERE = Path(__file__).resolve().parent
AUDIO_TYPES = frozenset(
    {
        "audio/mpeg",
        "audio/mp3",
        "audio/mp4",
        "audio/x-m4a",
        "audio/aac",
        "audio/ogg",
        "audio/opus",
        "application/octet-stream",
        "binary/octet-stream",
    }
)
MAX_BYTES = 300_000_000
TOTAL_TIMEOUT = 600.0
STALL_TIMEOUT = 30.0


def sniff(head: bytes) -> str:
    if head.startswith(b"ID3"):
        return "mp3 (ID3)"
    if len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "mp3 (frame sync)"
    if head[4:8] == b"ftyp":
        return "mp4/m4a"
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"RIFF"):
        return "wav"
    return "unknown"


def peak_rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--skip-existing", action="store_true")
    args = ap.parse_args()

    items = json.loads((HERE / "data" / "podcast_items.json").read_text())
    if args.limit:
        items = items[: args.limit]
    audio_dir = HERE / "data" / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    (HERE / "out").mkdir(exist_ok=True)
    results = []

    async with SafeHttpClient() as client:
        for it in items:
            url = it["enclosure_url"]
            rec: dict = {
                "item_id": it["id"],
                "feed": it["feed_title"],
                "title": it["title"][:80],
                "host": urlsplit(url).hostname,
            }
            # 1. default limits, as feed polling / extraction would use them
            try:
                await client.fetch(url)
                rec["default_probe"] = "ok"
            except SafeHttpError as exc:
                rec["default_probe"] = f"{type(exc).__name__}: {str(exc)[:90]}"

            target = audio_dir / f"{it['id']}.mp3"
            if args.skip_existing and target.exists():
                rec["status"] = "skipped (exists)"
                results.append(rec)
                continue
            # 2. audio-sized download
            t0 = time.monotonic()
            try:
                res = await client.fetch(
                    url,
                    max_bytes=MAX_BYTES,
                    total_timeout=TOTAL_TIMEOUT,
                    stall_timeout=STALL_TIMEOUT,
                    allowed_media_types=AUDIO_TYPES,
                )
            except SafeHttpError as exc:
                rec["status"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                results.append(rec)
                print(rec)
                continue
            dt = time.monotonic() - t0
            body = res.body_bytes
            target.write_bytes(body)
            rec.update(
                status="ok",
                http=res.status_code,
                final_host=urlsplit(res.final_url).hostname,
                redirected=res.final_url != url,
                content_type=res.content_type,
                bytes=len(body),
                seconds=round(dt, 1),
                mb_per_s=round(len(body) / 1e6 / dt, 1) if dt else None,
                sniff=sniff(body[:16]),
                peak_rss_mb=round(peak_rss_mb()),
            )
            del body, res
            results.append(rec)
            print({k: rec[k] for k in ("feed", "bytes", "seconds", "content_type", "sniff", "default_probe", "peak_rss_mb")})

    (HERE / "out" / "xa6_fetch.json").write_text(json.dumps(results, indent=1))
    print("wrote out/xa6_fetch.json")


if __name__ == "__main__":
    asyncio.run(main())
