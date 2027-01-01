# Investigation: Vacation Mode (a Client That Becomes the Server While Away)

- **Date:** 2026-12-30
- **Author:** Claude Code (Opus 5.6), at the project owner's request
- **Status:** Owner decisions Q1–Q5 recorded 2026-12-30 and Q6–Q8 recorded 2027-01-01 (§8). Ready for step 1 design. The rehearsal (§7, step 0) ran from 2026-12-30 to 2026-12-31 and is finished; results are in §7.1 and the conclusion in §7.3. Nothing has been designed or implemented.
- **Starting points from the owner:**
  1. SmartRSS has one backend on the home LAN. Clients can detach and reconnect.
  2. New: a client may be away long enough that it should also fetch the new articles the server would otherwise have fetched.
  3. A vacation client can be assumed to meet the server requirements (same models through Ollama, and so on). Software can be installed on the laptop as needed.
- **Related:** [ADR 0002](../decisions/0002-native-sync-api-and-detached-client-model.md) (detached clients), [ADR 0004](../decisions/0004-sync-watermark-aggregates-and-restore-epoch.md) (`instance_epoch`), [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md) (localhost client), [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md) (LAN security).

## 1. Summary

**Recommendation: move the server role to the laptop, rather than teaching the client to fetch.** Before the trip, the home database is copied to the laptop and home is frozen. The laptop runs the normal server stack on `localhost`. On return, the database is copied back. Only one server accepts changes at any time, so nothing has to be merged.

- Most of the mechanism exists: dump and restore, `instance_epoch` rotation, client re-bootstrap, and the client's "server address changed" flow.
- The missing parts are mainly safety: stopping both servers from being active, binding to loopback, tolerating bad networks, and keeping per-machine settings separate.
- The main weakness is that articles can be missed while the laptop is asleep or offline. If that matters, a second step lets home keep collecting raw articles, which are imported on return.

## 2. What happens today on a long absence

| Behaviour | Effect on a long trip |
|---|---|
| A detached client only has what it last synced | No new articles |
| Home keeps polling | Nothing is lost at home, but it isn't visible until return |
| Unread items expire after 30 days by default, counted from `fetched_at` | On a trip over 30 days, articles expire at home before they are seen |
| `sync_changes` is pruned after 90 days | The client gets `cursor_pruned` and re-bootstraps, which is handled |
| Client mutations older than 90 days are rejected (`clock_skew`) | Reads and stars from the start of a trip over 90 days are lost |

## 3. Options

| | Option | New articles while away | Conflicts on return | New code | Verdict |
|---|---|---|---|---|---|
| **A** | **Handoff:** the laptop becomes the only active server; home is frozen | Yes, while the laptop is awake and online | None | Small to medium | **Recommended first step** |
| **B** | **Fork and merge:** both run as full servers and merge on return | Yes | Many (§3.1) | Large | Reject |
| **C** | **Handoff + home collector:** A, but home keeps collecting raw articles | Yes, with gaps filled on return | One-way import only | A + medium | **Second step, if gaps matter** |
| **D** | **Tunnel to home** (VPN) | Yes, complete | None | Very small | Conflicts with a stated non-goal |
| **E** | **The browser client fetches feeds itself** | Partly | Many | Large | Reject |

- **D deserves an explicit "no".** If home stays powered and reachable, a VPN gives everything with almost no code. It is excluded only because public or VPN access is a stated non-goal, and it fails if home loses power or internet.
- **E fails on basics.** Browsers block most cross-origin feed requests, and the client has no extraction, clustering or enrichment. It would be a second backend in TypeScript.

### 3.1 Why B is expensive

Both servers would fetch the same article and give it a **different ID**. `poll_feed` creates `uuid4()` IDs, while the real identity is `(feed_id, guid)`. A merge would have to:

- remap item IDs in enrichments, embeddings, tags, transcripts, research sources, feedback, clusters and digest cross-references;
- reconcile clusters that were formed independently;
- resolve prompt, profile and settings versions edited on both sides;
- match feeds added on both sides.

That is a multi-master database for one person who is only ever in one place. Deterministic item IDs would help, but not with clusters or settings.

## 4. How a handoff would work

**Leaving (at home, on the LAN)**
1. The laptop client syncs until its outbox is empty.
2. Home stops its worker, stops accepting writes, and records a `handoff_id` and its current sync sequence.
3. Home is dumped. The laptop restores the dump, rotates `instance_epoch`, and becomes active.
4. The laptop client's address changes to `http://localhost:8080`. It asks for confirmation, then re-bootstraps.

**Away:** the laptop is a normal SmartRSS server. Every feature works, including adding feeds and Dig Deeper.

**Returning**
1. The client syncs to the laptop server until its outbox is empty. The laptop server is then frozen.
2. Home checks that the `handoff_id` matches and that its own sequence hasn't moved. This proves nothing was written at home.
3. Home restores the laptop's dump **into a new database**, rotates the epoch and becomes active. The old database is kept for rollback.
4. The client's address changes back to home.

**If the laptop is lost or broken:** home is told to reclaim the active role. It still has everything up to departure. Only the trip's reads, stars and articles are lost. A later return from the old handoff is refused.

### 4.1 What already works

| Need | Existing support |
|---|---|
| Copy everything | `scripts/backup.sh` and the README restore runbook; schema checks in `restore-drill.sh` |
| Client notices a different server state | Epoch mismatch → keep outbox, re-bootstrap, replay the last 48 hours of acknowledged changes |
| Client changes server address | `origin_confirm` state in `frontend/src/sync/engine.ts`; the runner takes `SMARTRSS_API_ORIGIN` |
| No re-pairing | Tokens are stored as plain SHA-256 hashes in `devices`, with no per-server secret, so they stay valid in the copy |
| Allowed origins | The default `ALLOWED_HOSTS` and `CORS_ALLOW_ORIGINS` already cover `localhost:8080` and `localhost:4180` |

## 5. Problems the design must solve

| # | Problem | Evidence | Direction |
|---|---|---|---|
| **V-1** | **Both servers could become active**, for example after `make setup` or `docker compose up` at home. The two histories then diverge silently. | No role or lease exists | Store the role in the database. API writes and all worker job claims check it. Stopping containers isn't enough. |
| **V-2** | **Switching the client in the wrong order loses changes.** The client pushes its outbox *before* it learns the epoch changed. A change to an article the target doesn't have is rejected as `entity_not_found` and removed from the outbox. | `executeSingleCycle` in `engine.ts`; `applyPushSuccessBatch` in `outbox.ts` | The return command must refuse until the outbox is flushed, or the client must check the epoch before pushing |
| **V-3** | **The laptop's server would be exposed on hotel Wi-Fi.** Compose publishes `${LAN_PORT}:80` on all interfaces, over plain HTTP. Docker-published ports usually bypass `ufw`. | `docker-compose.yml`; `LAN_PORT` is validated as an integer, so it can't carry an address | Add a bind-address setting; vacation mode uses `127.0.0.1` |
| **V-4** | **Bad networks look like broken feeds.** With a 60-minute interval, delays after each failure are about 1, 2, 4, 8, 16, then 24 hours. A feed is marked `broken` at the fifth failure, so polling can stay off for up to a day after Wi-Fi returns. | `compute_error_backoff`, run for this investigation; `BROKEN_ERROR_THRESHOLD = 5` | Check connectivity before dispatching polls. Don't count "no internet" against a feed. |
| **V-5** | **Per-machine settings travel with the database.** `app_settings.llm_chat_model` and `llm_num_ctx` override `.env`. A model chosen for the laptop would come back to home, and the reverse. | `db/models.py`, milestone `1k` | Keep the model choice per machine, or save and restore it at each handoff |
| **V-6** | **Versions must match.** The dump carries its schema version. | Alembic | Require the same release on both machines at both handoffs |
| **V-7** | **The laptop carries the full reading history and token hashes.** | Dump contents | Recommend disk encryption; delete dumps after a successful return |

**Checked and ruled out:** a captive-portal login page does not overwrite a feed's URL or title. Four sample HTML pages passed through the real `_parse_feed_bytes` were all rejected as malformed. They still count as feed errors (V-4).

### 5.1 Design consideration: explicit control over fetching (owner, 2026-12-31)

**Owner's point:** Wi-Fi quality and cost vary while travelling, so vacation mode may need an explicit on/off control for fetching, rather than starting whenever the laptop runs (including when the internet is unreachable). This is for the step 1 design, not the rehearsal.

**There is no real equivalent today.** The worker defaults to `WORKER_MODE=daemon` and the containers to `restart: unless-stopped`, so fetching resumes as soon as the laptop starts. The rehearsal showed this on 2026-12-31: feeds were polled within minutes of power-on, with nobody asking.

| Existing control | Why it isn't enough |
|---|---|
| `WORKER_MODE=cron` with `smartrss worker run-once` | Closest match: nothing is fetched until the command runs. Command line only, and changing mode means editing `.env` and restarting. |
| Pause LLM / quiet hours / enrichment schedule | Control model work, not feed polling |
| Pausing feeds, or "poll now" on a feed | One feed at a time |
| Stopping the worker container | Works, but also stops model work on articles already downloaded |

**Directions to consider:**
- A server-wide fetch setting with three values: **automatic**, **manual** ("Fetch now" only) and **off**. Vacation mode could default to manual. It should be visible in the client and survive restarts.
- Let it cover **all** outbound traffic: polling, full-text pages, research and PDFs, and podcast audio, which is probably the largest. Local model work and reading should continue while fetching is off.
- "Fetch now" should check connectivity first and report "no internet" without counting it against any feed. This complements V-4: the switch covers cost and choice, the check covers failure.
- Manual fetching makes gaps more likely, because feeds only list recent entries. The client should show when the last fetch happened. This also strengthens the case for the home collector (step 2).

## 6. Is this laptop ready? (`colombo`, checked 2026-12-30)

| Requirement | Found | Action |
|---|---|---|
| Docker with Compose | Not installed on 2026-12-30; installed since for the rehearsal | None |
| Disk | 3.1 TB free | None |
| Ollama | 0.40.26, no `OLLAMA_HOST` set in its service | Bind to the Docker bridge address so containers can reach it |
| Embedding model | `nomic-embed-text:latest` installed (the default) | Confirm home uses the same one; clustering compares vectors from one model only |
| **Chat model** | **32 GiB VRAM. The production model `qwen3.5:35b-a3b-q8_0` has 35.2 GiB of weights.** | **See below** |
| Transcription | No `whisper-server` | Optional; publisher transcripts still work |

**"The same models" is the one assumption that doesn't hold as configured.** Installing software doesn't fix it. The choices are:

1. **Use `gemma4:26b` on the laptop (chosen by the owner, Q3).** It is already installed, fits in VRAM and was the fastest of the three models timed below. The catalog lists it as experimental and it hasn't been through a `1l` bake-off, so relevance tiers may shift during a trip (measured in §7.1). Each enrichment records its model, so vacation items can be found and re-enriched later.
2. **Raise the GPU's share of memory in the BIOS**, if the laptop allows it. The OS currently sees 30 GiB, so this leaves little for everything else.
3. **Let the Q8 model spill into shared memory** (15.2 GiB more is visible to the GPU). Untested, and likely tight or slow.

**Timing on `colombo` (2026-12-30).** Ollama, `num_ctx=8192`, temperature 0, one 2,500-word text, a simplified JSON schema rather than the production prompt, three runs per model. All nine replies were valid JSON. This says nothing about summary quality or relevance tiers.

| Model | Thinking | Seconds per item, once loaded | Output tok/s |
|---|---|---|---|
| `gemma4:26b` | off | about 11 | 55 |
| `gpt-oss:20b` | low | about 14 | 42 |
| `qwen3.8:27b-mtp-q4_K_M` | off | about 37 | 23 |

**Why not `qwen3.6:35b`, the catalog's provisional pick for 32 GiB?** It isn't installed on `colombo`, and the owner's model list (`~/source/2604`, commit `56a0db8`, 2026-12-18) dropped it as superseded by `qwen4:35b-a3b`. That successor is rated 34.4 GiB in the catalog, is untested on this laptop, and missed the faithfulness gate in the [96 GiB evaluation](../evaluations/2026-12-06-96gib-qwen35-vs-qwen4.md).

**Follow-up outside this feature:** `backend/src/smartrss/llm/catalog.yaml` still recommends `qwen3.6:35b` for 32 GiB. A replacement should go through a `1l` bake-off first.

## 7. Suggested steps

| Step | Content | Outcome |
|---|---|---|
| **0. Rehearsal** (no product code) | Install Docker, restore a *copy* of a home backup on the laptop, bind to loopback with a Compose override, run for a day or two. Home stays active, the copy is thrown away, and the normal client stays pointed at home. | Real numbers: dump size, restore time, seconds per item, battery cost, articles missed, and `gemma4:26b` summaries and relevance tiers compared with production |
| **1. Handoff (option A)** | Role in the database, handoff / return / reclaim commands, loopback binding, connectivity check, per-machine model, a "Vacation server" badge in the client | Usable vacation mode |
| **2. Home collector (option C)** | Home keeps polling. On return, articles missing from the laptop's database, matched by `(feed_id, guid)` and then URL, are imported as new items and processed normally. | No gaps |

### 7.1 Rehearsal results (2026-12-30 to 2026-12-31)

The copy ran on `colombo` from 2026-12-30 22:57 UTC to 2026-12-31 21:36 UTC, including three longer periods powered off (about 10½, 2¼ and 2 hours). **Not tested:** sleep (the laptop was shut down each time, never suspended), and running while offline or on poor Wi-Fi.

**Operation**

| Measure | Result |
|---|---|
| Dump / database size | 18 MB / 55 MB |
| Restore time | 1.2 s (home dump of 2026-12-31 11:48 UTC, into a scratch database) |
| Restart after 10½ hours powered off | Containers restarted on their own and caught up in about 4 minutes, with no job or feed errors |
| Work done over the whole run | 332 feed polls and 97 enrichments, no failed jobs; hourly averages of 5–10 s per enrichment |
| Battery draw, whole laptop | About 16 W with the stack running but idle; up to 63 W while `gemma4:26b` generates |

**Battery cost is modest (estimate).** At about 47 W extra for 6 seconds, one enrichment uses roughly 0.08 Wh, so 100 articles use about 8 Wh, or 12% of this laptop's 69.5 Wh battery. This comes from short samples on 2026-12-31 and leaves out clustering calls. Idle draw with the stack stopped was not clearly different (19–22 W and still settling).

**Missed articles: none in a 10½-hour shutdown.** Home collected 38 articles after the first dump, and the laptop has all of them. Two BBC articles had a different `guid` on each side (`#0` and `#1`) for the same URL. They were read at home but unread on the laptop, so step 2 does need the URL match as well as `(feed_id, guid)`.

After the last restart (off from 19:17 to 21:22 UTC), eight of the busiest feeds were compared with the copy: all 196 entries they listed were already in it. That catch-up brought only 8 articles, which fits a quiet New Year's Eve afternoon and the feeds unsubscribed around 2026-12-30.

Longer shutdowns would lose articles. On 2026-12-31 the shortest feeds reached back about 20 hours (NPR), 25 hours (The Colorado Sun) and 35 hours (BBC News). Busier days would shorten that.

**V-4 also happens at home.** `hnrss.org` timed out six times in a row from home, so the feed was marked `broken` with its next attempt about 21 hours after the dump. The laptop fetched the same feed normally at first, but by 2026-12-31 21:22 UTC it was `degraded` there too, after three failures in a row (HTTP 502).

**Model comparison.** `smartrss eval bakeoff` with home's prompt, profile and `num_ctx=8192`, on 60 articles production had already rated: 40 at tier 4–5 and 20 at tier 1–3.

| | Production `qwen3.5:35b-a3b-q8_0` (stored) | `gemma4:26b` | `qwen3.8:27b-mtp-q4_K_M` |
|---|---|---|---|
| Valid replies | n/a | 60/60 | 60/60 |
| Same tier as production | n/a | 46/60 | 35/60 |
| Within one tier | n/a | 60/60 | 59/60 |
| Tier 4–5 articles kept at 4–5 | 40/40 | **31/40** | **25/40** |
| Tier 1–3 articles raised to 4–5 | 0/20 | 1/20 | 0/20 |
| Faithfulness: mean HHEM takeaway score | 0.771 | 0.768 | 0.729 |
| Takeaways scoring below 0.5 | 14.2% | 16.1% | 20.8% |
| Median seconds per article | 10.6 (at home) | 6.5 | 21.7 |

- **`qwen3.8:27b` is about three times slower than Gemma and not more accurate** on either measure. Its faithfulness is below production's (95% interval for the difference: -0.079 to -0.006). Its gap to Gemma is not conclusive (-0.077 to 0.003).
- **Gemma's faithfulness can't be told apart from production's** (-0.045 to 0.034).
- **Gemma rates some important articles lower.** All nine it moved out of tier 4–5 went to tier 3, none lower. All 16 Hugging Face articles stayed at tier 4–5, so among the other 24 it kept 15. A second Gemma pass gave the same tier for 58 of 60 articles, so this is a consistent lean rather than noise.
- **Recommendation:** keep `gemma4:26b` for trips (Q3), and look at tier 3 as well as 4–5 while away.

**Limits:** "same tier" measures agreement with production, not with the owner, because there are no thumbs votes or stars to compare against. HHEM is an automated check of takeaways against the source text. The high-tier sample leans towards one feed. `qwen3.8:27b` ran only once.

### 7.2 Deciding on step 2, and process

**How to decide on step 2:** feeds only list their latest entries. If a feed lists 20 and publishes 40 a day, a laptop asleep for more than 12 hours misses some. The rehearsal found no gap for shutdowns of up to 10½ hours; the shortest feed reached back about 20 hours.

**Step 2 stays simple** because home makes no user changes while frozen. It could also support **unplanned** trips: the laptop starts from its last nightly backup copy while home, unaware, acts as the collector. Changes made between that backup and departure need extra care.

**Process:** step 1 needs a requirements update, a new ADR (single active server, handoff), a component design and both reviews. It adds a migration, so it needs a **minor release** (`development-process.md` §4.4).

### 7.3 Conclusion

- **The handoff approach (option A) holds up.** A laptop copy restored in seconds, recovered from each shutdown by itself, missed nothing and ran acceptably on `gemma4:26b`.
- **Leave step 2 (home collector) out of step 1** (owner decision Q6). It only matters when the laptop is off or offline for most of a day. Manual fetching (§5.1) would make that more likely, so revisit it after a real trip.
- **Carry into the step 1 design:** V-1 to V-7, the fetch control (§5.1), and tests for sleep and for offline or poor Wi-Fi, which the rehearsal did not cover.
- **The handoff itself is unproven.** Only the outbound copy was exercised; freezing home, the return and reclaiming were not.
- **Next step:** Antigravity drafts the requirements update, ADR and component design listed under Process in §7.2, for design review.

## 8. Owner decisions

Q1–Q5 were decided on 2026-12-30, and Q6–Q8 on 2027-01-01 after the rehearsal.

| # | Question | Decision |
|---|---|---|
| **Q1** | Handoff (A), or reopen the no-VPN rule (D)? | **Handoff (A).** The no-VPN rule stays. |
| **Q2** | Does home stay powered on while you're away? | **Yes.** Step 2 stays possible; whether to build it depends on the gap measured in the rehearsal. |
| **Q3** | Is a different chat model acceptable on trips? | **Yes, `gemma4:26b`**, with its quality checked in the rehearsal (§6). |
| **Q4** | Must it work for trips you didn't prepare for? | **Not in step 1.** It can be reconsidered with step 2. |
| **Q5** | Could two vacation clients be away at once? | **No.** One active server at a time; others stay normal detached clients. |
| **Q6** | Is the home collector (step 2) part of step 1? | **No.** Revisit it after a real trip. |
| **Q7** | What is the default fetch setting while away (§5.1)? | **Manual**, with "Fetch now" and a visible last-fetch time. |
| **Q8** | What can other clients do while home is frozen? | **Read only.** They keep their changes queued until home is active again. |

**Left for the design (from Q8):** how those queued changes are applied after home restores the laptop's database and rotates its epoch. V-2 applies here too: a queued change must not be lost because a client pushes before it notices the new epoch, or because home isn't active yet.

## 9. How this was checked

- Read the sync, polling, job, settings and client code and the approved docs at `10af0ed` (`v1.0.5`).
- Ran the feed parser and backoff functions in a throwaway environment (Python 3.14, not the project's pinned environment).
- Inspected `colombo` directly. Home answered its public health check with `1.0.5`.
- **Not checked:** no handoff was run end to end.
- Rehearsal results (§7.1) come from the laptop copy and a home dump taken 2026-12-31 11:48 UTC. The later shutdowns were checked against the live feeds, not against home. The rehearsal copy, home dumps, and bake-off report and dataset were deleted on 2026-12-31; only the summary in §7.1 remains.
