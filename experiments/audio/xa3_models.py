"""X-A3: compare ASR engines/settings against publisher transcripts.

Usage (repo root):
    backend/.venv/bin/python -I experiments/audio/xa3_models.py [--minutes 15]

Reference: the Interconnects episodes publish a timestamped transcript in the
feed HTML ("<strong>HH:MM:SS Speaker:</strong> text"). For each episode we cut
the audio at the first reference paragraph starting at or after --minutes, so
reference and clip cover exactly the same speech, then run each configuration
and score:
  - WER (lowercase, punctuation stripped);
  - proper-noun recall: capitalised reference words (not sentence-initial,
    >= 3 letters, not common words) found anywhere in the hypothesis;
  - punctuation marks per 100 words, and the share of words capitalised;
  - wall time.
Needs WHISPER_DIR (default /home/mev/source/whisper.cpp) builds and models, plus
data/models/ggml-silero-v6.2.0.bin and ggml-parakeet-tdt-0.6b-v3-f16.bin.
Writes out/xa3/<episode>/<config>.txt and out/xa3_results.json / .md.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WHISPER = Path(os.environ.get("WHISPER_DIR", "/home/mev/source/whisper.cpp"))
CLI = WHISPER / "build-rocm" / "bin" / "whisper-cli"
PARAKEET = WHISPER / "build-rocm" / "bin" / "parakeet-cli"
M = WHISPER / "models"
VAD = HERE / "data" / "models" / "ggml-silero-v6.2.0.bin"
PKT = HERE / "data" / "models" / "ggml-parakeet-tdt-0.6b-v3-f16.bin"
TURBO_Q8 = M / "ggml-large-v3-turbo-q8_0.bin"

PARA_RE = re.compile(r"<p><strong>(\d\d):(\d\d):(\d\d) ([^<:]{1,60}):</strong>(.*?)</p>", re.S)
COMMON = set(
    "the and but this that what when where which who why how there then they their "
    "yes yeah okay well also so now just like you your our its it's i'm we're".split()
)


def strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


def reference(item: dict, minutes: float) -> tuple[str, float, str]:
    h = re.sub(r"</?span[^>]*>", "", item["raw_summary"])  # one episode wraps text in <span>
    paras = [
        (int(a) * 3600 + int(b) * 60 + int(c), strip_tags(t)) for a, b, c, _spk, t in PARA_RE.findall(h)
    ]
    cut = next(ts for ts, _ in paras if ts >= minutes * 60)
    ref = " ".join(t for ts, t in paras if ts < cut)
    notes = strip_tags(h[: h.find("Transcript")])
    return re.sub(r"\s+", " ", ref).strip(), float(cut), re.sub(r"\s+", " ", notes)


def norm_words(s: str) -> list[str]:
    s = s.lower().replace("’", "'")
    s = re.sub(r"[^a-z0-9' ]+", " ", s)
    return [w.strip("'") for w in s.split() if w.strip("'")]


def wer(ref: list[str], hyp: list[str]) -> float:
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h))
        prev = cur
    return prev[-1] / max(1, len(ref))


def clean(ws: list[str]) -> list[str]:
    """Drop fillers and immediate repeats: the publisher transcripts are edited."""
    out: list[str] = []
    for w in ws:
        if w in {"um", "uh", "mm", "hmm"} or (out and out[-1] == w):
            continue
        out.append(w)
    s = f" {' '.join(out)} "
    for p in (" you know ", " i mean ", " kind of ", " sort of "):
        s = s.replace(p, " ")
    return s.split()


def proper_nouns(ref: str) -> set[str]:
    out = set()
    for sent in re.split(r"[.!?]\s+", ref):
        toks = re.findall(r"[A-Za-z][A-Za-z0-9\-]+", sent)
        for t in toks[1:]:
            if t[0].isupper() and len(t) >= 3 and t.lower() not in COMMON:
                out.add(t.lower())
    return out


def style(text: str) -> tuple[float, float]:
    words = text.split()
    if not words:
        return 0.0, 0.0
    punct = len(re.findall(r"[.,?!]", text)) / len(words) * 100
    caps = sum(1 for w in words if w[:1].isupper()) / len(words)
    return round(punct, 1), round(caps, 3)


def make_prompt(item: dict, notes: str) -> str:
    # Raw title + show notes up to ~700 chars. Harmful: notes contain chapter
    # timestamps, which Whisper then copies into the transcript as text.
    return f"{item['title']}. {notes}"[:700]


def names_prompt(item: dict, notes: str) -> str:
    # Title + unique capitalised terms from the show notes, no digits or timestamps.
    terms: list[str] = []
    for t in re.findall(r"\b[A-Z][A-Za-z\-]{2,}(?:\s[A-Z][A-Za-z\-]{2,})*", f"{item['title']} {notes}"):
        if t.lower() not in COMMON and t not in terms:
            terms.append(t)
    title = re.sub(r"[0-9#:]+", "", item["title"]).strip()
    return (f"{title}. Names: " + ", ".join(terms))[:600] + "."


def run(cmd: list[str], out_base: Path) -> tuple[str, float]:
    t0 = time.monotonic()
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    dt = time.monotonic() - t0
    return Path(f"{out_base}.txt").read_text(), dt


def configs(clip: Path, out: Path, prompt: str, names: str) -> dict[str, list[str]]:
    base = [str(CLI), "-t", "8", "-np", "-otxt", "-f", str(clip)]
    vad = ["--vad", "-vm", str(VAD)]
    p = ["--prompt", prompt]
    n = ["--prompt", names]
    return {
        "turbo-q8": base + ["-m", str(TURBO_Q8), "-of", str(out / "turbo-q8")],
        "turbo-q8+notes": base + ["-m", str(TURBO_Q8), *p, "-of", str(out / "turbo-q8+notes")],
        "turbo-q8+vad": base + ["-m", str(TURBO_Q8), *vad, "-of", str(out / "turbo-q8+vad")],
        "turbo-q8+mc0": base + ["-m", str(TURBO_Q8), "-mc", "0", "-of", str(out / "turbo-q8+mc0")],
        "turbo-q8+notes+vad": base
        + ["-m", str(TURBO_Q8), *p, *vad, "-of", str(out / "turbo-q8+notes+vad")],
        "turbo-q8+names": base + ["-m", str(TURBO_Q8), *n, "-of", str(out / "turbo-q8+names")],
        "turbo-q8+names+vad": base
        + ["-m", str(TURBO_Q8), *n, *vad, "-of", str(out / "turbo-q8+names+vad")],
        "turbo-f16": base + ["-m", str(M / "ggml-large-v3-turbo.bin"), "-of", str(out / "turbo-f16")],
        "medium.en": base + ["-m", str(M / "ggml-medium.en.bin"), "-of", str(out / "medium.en")],
        "parakeet-v3": [
            str(PARAKEET), "-t", "8", "-np", "-otxt", "-m", str(PKT), "-f", str(clip),
            "-of", str(out / "parakeet-v3"),
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=15.0)
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()
    items = [
        i for i in json.loads((HERE / "data" / "podcast_items.json").read_text())
        if i["feed_title"] == "Interconnects"
    ]
    old = HERE / "out" / "xa3_results.json"
    results = [r for r in json.loads(old.read_text())] if (args.only and old.exists()) else []
    if args.only:
        results = [r for r in results if r["config"] not in args.only]
    for ep, item in enumerate(items, 1):
        ref, cut, notes = reference(item, args.minutes)
        out = HERE / "out" / "xa3" / f"ep{ep}"
        out.mkdir(parents=True, exist_ok=True)
        clip = out / "clip.wav"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(HERE / "data" / "audio" / f"{item['id']}.mp3"),
             "-t", str(cut), "-ar", "16000", "-ac", "1", str(clip)],
            check=True,
        )
        (out / "reference.txt").write_text(ref)
        ref_w = norm_words(ref)
        nouns = proper_nouns(ref)
        for name, cmd in configs(clip, out, make_prompt(item, notes), names_prompt(item, notes)).items():
            if args.only and name not in args.only:
                continue
            text, dt = run(cmd, out / name)
            hyp_w = norm_words(text)
            hyp_set = set(hyp_w)
            punct, caps = style(text)
            rec = {
                "episode": ep,
                "title": item["title"][:60],
                "clip_s": cut,
                "config": name,
                "wer": round(wer(ref_w, hyp_w), 4),
                "wer_clean": round(wer(clean(ref_w), clean(hyp_w)), 4),
                "ref_words": len(ref_w),
                "hyp_words": len(hyp_w),
                "noun_recall": round(len([n for n in nouns if n in hyp_set]) / max(1, len(nouns)), 3),
                "nouns": len(nouns),
                "punct_per_100w": punct,
                "caps_share": caps,
                "seconds": round(dt, 1),
                "x_realtime": round(cut / dt, 1),
            }
            results.append(rec)
            print(rec)
    (HERE / "out" / "xa3_results.json").write_text(json.dumps(results, indent=1))
    by: dict[str, list[dict]] = {}
    for r in results:
        by.setdefault(r["config"], []).append(r)
    lines = ["| Config | WER (mean) | WER, fillers removed | Proper-noun recall | Punct /100 w | Caps share | × real time |",
             "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name, rs in by.items():
        n = len(rs)
        lines.append(
            f"| {name} | {sum(r['wer'] for r in rs) / n:.1%} | {sum(r['wer_clean'] for r in rs) / n:.1%} | {sum(r['noun_recall'] for r in rs) / n:.0%} | "
            f"{sum(r['punct_per_100w'] for r in rs) / n:.1f} | {sum(r['caps_share'] for r in rs) / n:.2f} | "
            f"{sum(r['x_realtime'] for r in rs) / n:.0f}× |"
        )
    (HERE / "out" / "xa3_summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
