"""X-4: static mock of a "Digest" tab, from X-1 entries + X-2 tiers + X-3 coverage.

Usage (repo root): backend/.venv/bin/python -I experiments/digest/x4_mockup.py [--highlight 4]
Writes out/x4_mockup.html (git-ignored: it contains newsletter text). Open it in a browser.
"""

from __future__ import annotations

import argparse
import html
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
COVER_SIM = 0.88  # X-3: >=0.88 judged ~90% same-story; 0.81-0.88 ~25%

CSS = """
:root{color-scheme:light dark;--bg:#fbfaf8;--fg:#1d1d1b;--muted:#6b6a66;--line:#e6e3dd;
--card:#fff;--hi:#fff6df;--hi-line:#e9b949;--chip:#efede8;--accent:#2f6fb5}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe7;--muted:#9a988f;--line:#2c2b29;
--card:#1e1d1b;--hi:#2c2617;--hi-line:#b98c22;--chip:#2a2926;--accent:#7fb0ea}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
header.top{padding:20px 28px;border-bottom:1px solid var(--line)}
header.top h1{margin:0;font-size:18px}header.top p{margin:4px 0 0;color:var(--muted);font-size:13px}
nav{display:flex;gap:6px;flex-wrap:wrap;padding:12px 28px;border-bottom:1px solid var(--line)}
nav button{border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:999px;
padding:5px 12px;font-size:13px;cursor:pointer}nav button[aria-pressed=true]{border-color:var(--accent);color:var(--accent)}
main{max-width:860px;margin:0 auto;padding:20px 28px 60px}
.digest{display:none}.digest.on{display:block}
.dh h2{margin:0 0 4px;font-size:20px;line-height:1.3}.meta{color:var(--muted);font-size:13px}
.tabs{display:flex;gap:18px;margin:16px 0 8px;border-bottom:1px solid var(--line);font-size:14px}
.tabs span{padding:6px 0;color:var(--muted)}.tabs span.cur{color:var(--fg);border-bottom:2px solid var(--fg)}
.controls{display:flex;gap:14px;align-items:center;margin:10px 0 18px;font-size:13px;color:var(--muted)}
h3.sec{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:22px 0 8px}
.e{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:8px 0;
display:grid;grid-template-columns:34px 1fr;gap:4px 12px}
.e.hi{background:var(--hi);border-color:var(--hi-line)}
.tier{grid-row:span 3;font-weight:600;font-size:13px;text-align:center;border-radius:6px;padding:3px 0;
background:var(--chip);height:fit-content;font-variant-numeric:tabular-nums}
.e.hi .tier{background:var(--hi-line);color:#1d1d1b}
.hl{font-weight:600}.gist{color:var(--fg);opacity:.85;font-size:14px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;font-size:12.5px;color:var(--muted)}
.row a{color:var(--accent);text-decoration:none}.row a:hover{text-decoration:underline}
.cov{border:1px solid var(--line);border-radius:999px;padding:0 8px}
.btn{border:1px solid var(--line);border-radius:6px;padding:0 7px;color:var(--fg)}
.ts{font-variant-numeric:tabular-nums}
body.hide-low .e:not(.hi){display:none}body.hide-cov .e.covered{display:none}
.why{font-style:italic}
"""


def esc(s: str | None) -> str:
    return html.escape(s or "")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--highlight", type=int, default=4)
    args = ap.parse_args()
    scored = json.loads((HERE / "out" / "x2_scored.json").read_text())
    cov_path = HERE / "out" / "x3_coverage.json"
    coverage = {}
    if cov_path.exists():
        for r in json.loads(cov_path.read_text()):
            coverage[(r["digest"], r["headline"])] = r

    nav, bodies = [], []
    for n, d in enumerate(scored):
        entries = d["entries"]
        n_hi = sum(1 for e in entries if (e.get("llm") or {}).get("tier", 0) >= args.highlight)
        n_cov = 0
        sections: list[tuple[str | None, list[str]]] = []
        for e in entries:
            llm = e.get("llm") or {}
            tier = llm.get("tier")
            cov = coverage.get((d["title"], e["headline"]))
            covered_by = None
            if cov and cov["url_hits"]:
                covered_by = f"Also in {cov['url_hits'][0]['feed']} (same link)"
            elif cov and cov["best_sim"] >= COVER_SIM:
                covered_by = f"Also in {cov['best_feed']} ({cov['best_sim']:.2f})"
            n_cov += bool(covered_by)
            classes = ["e"]
            if tier and tier >= args.highlight:
                classes.append("hi")
            if covered_by:
                classes.append("covered")
            links = " · ".join(
                f'<a href="{esc(link["url"])}" target="_blank" rel="noopener noreferrer">{esc(link["domain"])}</a>'
                for link in e["links"][:4]
            )
            ts = f'<span class="ts">▶ {esc(e["timestamp"])}</span>' if e.get("timestamp") else ""
            cov_html = f'<span class="cov" title="{esc(cov["best_title"]) if cov else ""}">{esc(covered_by)}</span>' if covered_by else ""
            card = (
                f'<div class="{" ".join(classes)}"><div class="tier" title="relevance tier">{tier or "–"}</div>'
                f'<div class="hl">{esc(e["headline"])}</div>'
                f'<div class="gist">{esc(llm.get("gist") or e.get("gist"))}'
                + (f' <span class="why">— {esc(llm.get("why"))}</span>' if llm.get("why") else "")
                + f'</div><div class="row">{ts}{links}{cov_html}<span class="btn">Dig Deeper</span></div></div>'
            )
            if not sections or sections[-1][0] != e.get("section"):
                sections.append((e.get("section"), []))
            sections[-1][1].append(card)
        body = "".join(
            (f'<h3 class="sec">{esc(sec)}</h3>' if sec else "") + "".join(cards)
            for sec, cards in sections
        )
        label = d["title"][:34] + ("…" if len(d["title"]) > 34 else "")
        nav.append(f'<button data-i="{n}" aria-pressed="{str(n == 0).lower()}">{esc(label)}</button>')
        bodies.append(
            f'<section class="digest{" on" if n == 0 else ""}" id="d{n}"><div class="dh">'
            f'<h2>{esc(d["title"])}</h2><div class="meta">{esc(d["feed"])} · {esc((d["published_at"] or "")[:10])}'
            f' · {len(entries)} stories · {n_hi} highlighted (tier ≥ {args.highlight}) · {n_cov} also in your feeds'
            f' · digest tier today: {d.get("item_relevance_tier")}</div></div>'
            '<div class="tabs"><span>Summary</span><span class="cur">Digest</span><span>Extracted</span><span>Original</span></div>'
            f'{body}</section>'
        )

    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>SmartRSS digest tab — X-4 mock</title>
<style>{CSS}</style></head><body>
<header class="top"><h1>Digest tab mock-up (experiment X-4)</h1>
<p>Static mock built from experiments X-1 (split), X-2 (LLM gist + tier) and X-3 (coverage). Not the real client.</p></header>
<nav>{''.join(nav)}</nav>
<main><div class="controls"><label><input type="checkbox" id="lo"> Only highlighted</label>
<label><input type="checkbox" id="cv"> Hide stories already in my feeds</label></div>
{''.join(bodies)}</main>
<script>
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>{{
 document.querySelectorAll('nav button').forEach(x=>x.setAttribute('aria-pressed','false'));
 b.setAttribute('aria-pressed','true');
 document.querySelectorAll('.digest').forEach(s=>s.classList.remove('on'));
 document.getElementById('d'+b.dataset.i).classList.add('on');}});
document.getElementById('lo').onchange=e=>document.body.classList.toggle('hide-low',e.target.checked);
document.getElementById('cv').onchange=e=>document.body.classList.toggle('hide-cov',e.target.checked);
</script></body></html>"""
    out = HERE / "out" / "x4_mockup.html"
    out.write_text(page)
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
