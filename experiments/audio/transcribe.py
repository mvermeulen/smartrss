"""Transcribe downloaded episodes with whisper.cpp into segment JSON.

Usage (repo root):
    backend/.venv/bin/python -I experiments/audio/transcribe.py --feed "Last Week in AI" --with-entries
    backend/.venv/bin/python -I experiments/audio/transcribe.py --ids <item_id> ...

Default configuration is the X-A3 pick (large-v3-turbo-q8_0, ROCm, Silero VAD).
Writes out/transcripts/<item_id>.json:
    {"item_id", "title", "config", "audio_s", "wall_s", "segments": [{"start", "end", "text"}]}
Skips items that already have a transcript unless --force.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WHISPER = Path(os.environ.get("WHISPER_DIR", "/home/mev/source/whisper.cpp"))
CLI = WHISPER / "build-rocm" / "bin" / "whisper-cli"
MODEL = WHISPER / "models" / "ggml-large-v3-turbo-q8_0.bin"
VAD = HERE / "data" / "models" / "ggml-silero-v6.2.0.bin"
OUT = HERE / "out" / "transcripts"


def duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return float(out.strip())


def transcribe(item: dict, *, vad: bool = True, force: bool = False) -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    target = OUT / f"{item['id']}.json"
    if target.exists() and not force:
        return json.loads(target.read_text())
    audio = HERE / "data" / "audio" / f"{item['id']}.mp3"
    base = OUT / f"{item['id']}.whisper"
    cmd = [str(CLI), "-m", str(MODEL), "-t", "8", "-np", "-oj", "-of", str(base), "-f", str(audio)]
    if vad:
        cmd += ["--vad", "-vm", str(VAD)]
    t0 = time.monotonic()
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wall = time.monotonic() - t0
    raw = json.loads(Path(f"{base}.json").read_text(errors="replace"))
    segs = [
        {
            "start": s["offsets"]["from"] / 1000,
            "end": s["offsets"]["to"] / 1000,
            "text": s["text"].strip(),
        }
        for s in raw["transcription"]
    ]
    rec = {
        "item_id": item["id"],
        "title": item["title"],
        "feed": item["feed_title"],
        "config": f"{MODEL.name}{'+vad' if vad else ''}",
        "audio_s": round(duration(audio), 1),
        "wall_s": round(wall, 1),
        "words": sum(len(s["text"].split()) for s in segs),
        "segments": segs,
    }
    target.write_text(json.dumps(rec))
    Path(f"{base}.json").unlink()
    return rec


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--feed")
    ap.add_argument("--with-entries", action="store_true", help="only items with timestamped digest entries")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-vad", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    items = json.loads((HERE / "data" / "podcast_items.json").read_text())
    if args.ids:
        items = [i for i in items if i["id"] in args.ids]
    if args.feed:
        items = [i for i in items if i["feed_title"] == args.feed]
    if args.with_entries:
        items = [
            i for i in items
            if any(e.get("timestamp_seconds") is not None for e in (i["digest_entries"] or []))
        ]
    if args.limit:
        items = items[: args.limit]
    for it in items:
        rec = transcribe(it, vad=not args.no_vad, force=args.force)
        print(
            f"{it['title'][:50]:50s} audio={rec['audio_s'] / 60:.0f} min wall={rec['wall_s']} s "
            f"x{rec['audio_s'] / rec['wall_s']:.0f} words={rec['words']} segs={len(rec['segments'])}"
        )


if __name__ == "__main__":
    main()
