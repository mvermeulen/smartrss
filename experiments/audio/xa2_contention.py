"""X-A2: how much do whisper.cpp and the LLM slow each other down on one iGPU?

Usage (repo root):
    backend/.venv/bin/python -I experiments/audio/xa2_contention.py [--clip PATH]

1. whisper alone: transcribe the clip (default: whisper.cpp's 27.8-min
   samples/diffusion2023-07-03.flac) with the X-A3 pick.
2. LLM alone: 3 enrichment-sized requests (production enrichment system prompt,
   ~3,000-word article, up to 400 output tokens) to the production model.
3. Both at once: start whisper, and send LLM requests back to back until it ends.
Reports whisper wall time and the LLM's prompt and generation tokens per second
in each phase. Writes out/xa2_contention.json. Run when the worker queue is idle.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import threading
import time
from pathlib import Path

import httpx

from smartrss.llm.prompts import DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE

HERE = Path(__file__).resolve().parent
WHISPER = Path(os.environ.get("WHISPER_DIR", "/home/mev/source/whisper.cpp"))
MODEL = "qwen3.5:35b-a3b-q8_0-ctx256k"


def whisper_cmd(clip: Path) -> list[str]:
    return [
        str(WHISPER / "build-rocm" / "bin" / "whisper-cli"),
        "-m", str(WHISPER / "models" / "ggml-large-v3-turbo-q8_0.bin"),
        "-t", "8", "-np", "--vad", "-vm", str(HERE / "data" / "models" / "ggml-silero-v6.2.0.bin"),
        "-f", str(clip),
    ]


def article() -> str:
    # Any ~3,000-word text will do: use the first transcript available.
    tr = json.loads(next((HERE / "out" / "transcripts").glob("*.json")).read_text())
    return " ".join(" ".join(s["text"] for s in tr["segments"]).split()[:3000])


def llm_once(client: httpx.Client, text: str, salt: int) -> dict:
    body = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": DEFAULT_ENRICHMENT_SYSTEM_TEMPLATE},
            # salt defeats Ollama's prompt cache so every request pays full prompt evaluation
            {"role": "user", "content": f"Request {salt}.\n## Article Content\n<<<\n{text}\n>>>\nReturn only JSON."},
        ],
        "format": "json",
        "stream": False,
        "think": False,
        "keep_alive": "10m",
        "options": {"temperature": 0.1, "num_ctx": 8192, "num_predict": 400},
    }
    t0 = time.monotonic()
    d = client.post("/api/chat", json=body).json()
    return {
        "wall_s": round(time.monotonic() - t0, 1),
        "prompt_tps": round(d["prompt_eval_count"] / (d["prompt_eval_duration"] / 1e9), 1),
        "gen_tps": round(d["eval_count"] / (d["eval_duration"] / 1e9), 1),
        "prompt_tokens": d["prompt_eval_count"],
    }


def summarise(runs: list[dict]) -> dict:
    return {
        "n": len(runs),
        "prompt_tps": statistics.median(r["prompt_tps"] for r in runs),
        "gen_tps": statistics.median(r["gen_tps"] for r in runs),
        "wall_s": statistics.median(r["wall_s"] for r in runs),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clip", default=str(WHISPER / "samples" / "diffusion2023-07-03.flac"))
    args = ap.parse_args()
    clip = Path(args.clip)
    text = article()
    res: dict = {}
    with httpx.Client(base_url="http://localhost:11434", timeout=900) as client:
        llm_once(client, text, -1)  # load the model
        t0 = time.monotonic()
        subprocess.run(whisper_cmd(clip), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        res["whisper_alone_s"] = round(time.monotonic() - t0, 1)
        print("whisper alone", res["whisper_alone_s"])

        alone = [llm_once(client, text, i) for i in range(3)]
        res["llm_alone"] = summarise(alone)
        print("llm alone", res["llm_alone"])

        t0 = time.monotonic()
        proc = subprocess.Popen(whisper_cmd(clip), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        done: dict[str, float] = {}
        watcher = threading.Thread(target=lambda: (proc.wait(), done.setdefault("t", time.monotonic())))
        watcher.start()
        both = []
        i = 100
        while proc.poll() is None:
            both.append(llm_once(client, text, i))
            i += 1
        watcher.join()
        res["whisper_concurrent_s"] = round(done["t"] - t0, 1)
        res["llm_concurrent"] = summarise(both)
        res["llm_concurrent_runs"] = both
        print("concurrent", res["llm_concurrent"], "whisper", res["whisper_concurrent_s"])
    res["clip"] = clip.name
    (HERE / "out" / "xa2_contention.json").write_text(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
