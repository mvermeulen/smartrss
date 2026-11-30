# User-Test Review — Milestones `1a`–`1e` on a Live Deployment

- **Date**: 2026-11-29 (opened 11:19 MST); live test **closed 2026-11-30 08:30 MST**
- **Scope**: `main` at `cd088ae` (Merge PR #6, `milestone/1e`), on a single Ubuntu 26.04 host (`loveland`, Ryzen AI Max+ PRO 495, LAN `10.0.0.64`, Docker 29.1.3 / Compose 2.40.3).
  - **Setup:** a fresh `make setup` in daemon mode.
  - **Data:** the 1a–1c soak backup (`smartrss-20261127T205831Z.dump`: 10 feeds, 1,164 items) restored with the production restore runbook, then upgraded through migrations `0003`–`0005`. This tests the real upgrade path from `1c` to `1e`.
  - **LLM:** host Ollama 0.40.18, with `qwen3.5:35b-a3b-q8_0-ctx256k` for chat and `nomic-embed-text:latest` for embeddings.
  - **Clients:** the localhost runner (`make install-client`, `http://localhost:4180`) and the LAN `web` container (`http://10.0.0.64:8080`).

  This review covers the running system, the setup, restore and upgrade runbooks, enrichment, and clustering. It is not a full code re-review.
- **Checked against**: [`1d-ops`](../design/1d-ops-setup-and-cli.md), [`1d`](../design/1d-llm-adapter-and-enrichment.md), [`1e`](../design/1e-deduplication-and-clustering.md), [`README.md`](../../README.md), the [`1a`–`1c` user-test review](2026-11-26-1a-1c-user-test-implementation-review.md) (items carried forward), [`review-checklist.md`](../review-checklist.md)
- **Reviewer**: Claude Code (Opus 5.5), at the project owner's request
- **Finding prefix**: `Y-`
- **Status**: `Verified (2026-11-30)` — all findings `Y-01`–`Y-10` and follow-ups resolved. `Y-01`–`Y-08` (with `Y-05-F1`, `Y-06-F1`, `Y-02-F1`, `Y-04-F1`, `Y-08-F1`) were **Approved by project owner 2026-11-29** and confirmed live. `Y-09` and `Y-10` (with `Y-09-F1`, `Y-10-F1`) were verified in passes 3 and 4 (2026-11-30, all revert-proven) and **Approved by project owner 2026-11-30**. Owner decisions 2026-11-30: `schema: ahead` stays warn-only; `make up` and `setup-server.sh` stop the worker before migrating. The live test closed 2026-11-30.

## Review outcome

> **Close-out (2026-11-30):** the live test ended after about 21 hours of running time. `Y-01`–`Y-08` are fixed, approved, and confirmed on the live system; `Y-06` went from 23 failed polls in 141 to 0 in 282. Two Minor findings found after approval remain open for Antigravity: `Y-09` (upgrade order and schema guard) and `Y-10` (prompt overflow). Untested checklist items carry forward to the next live session. Details are in *Trial close-out* at the end.

The `1c` → `1e` upgrade worked on real data, and the new milestones work end to end on a live deployment with 23 feeds, 3 clients and a real local model:

- **Setup, restore and upgrade.** `make setup` in daemon mode took 41 s. The 1a–1c dump restored, the epoch rotated, and migrations `0003`–`0005` ran in 1.8 s. `E-12`'s re-canonicalization left 0 of 1,164 items with tracking parameters. The only friction was the runbook's host-shell variables (`Y-01`).
- **Sync across a restore and across clients.** The pre-restore `1c` client re-bootstrapped on the new epoch with its old token, and its 48 post-backup reads were re-applied. A second host was paired from the UI (as a LAN `web` client and as a localhost runner), a stale device was revoked, and the `U-08` server-address guard worked. Category moves, the full-text toggle, 8 splits (including the `J-09` tombstone) and "Mark cluster read" reached every active client within 21–54 s. 308 mutations since 11:28, all `applied`; no re-bootstraps after the first.
- **Pipeline.** 1,687 jobs, all `done`, with 0 failed or dead-lettered. The first-import cap held on 14 new feeds (566 overflow items stored as `expired`). Extraction, embedding, clustering and enrichment ran without errors; `llm health` stayed `ok` for chat and embeddings.
- **Clustering.** About 13 cross-source joins today were the same story, including joins between new feeds and BBC items from before the restore. There was one borderline false split (Spain, §3a) and one false merge, which was caused by bad extraction, not by clustering (`Y-05`).
- **UI.** Owner-confirmed: tag and tier filters, relevance sort, enrichment cards, Split, Mark cluster read, and `j`/`k` in grouped and flat views.

The findings:

- **`Y-05` (Major):** boilerplate stored as extracted text. On The Register, 9 of 10 items got the same sidebar block, which gave wrong summaries and tiers and auto-merged 9 unrelated articles into one cluster that anti-snowball couldn't stop. The class is general: paywall, consent and bot-check pages behave the same way.
- **`Y-06` (Minor):** in daemon mode about 1 poll in 6 fails with `ReadError` on a stale pooled connection, so Feed Health keeps flapping to `degraded`. It's still happening: 21 of 135 polls since the restore.
- **`Y-09` (Minor, found after approval):** the documented upgrade order (`make up`, then `make migrate`) starts the new worker before the migration. Nothing checks the schema version, so 10 polls failed with `UndefinedColumn` and their feeds dropped to `degraded` for about a minute, until the job retry succeeded.
- **`Y-10` (Minor, found live 2026-11-30):** the prompt-size estimate (UTF-8 bytes ÷ 3.5) undercounts dense text. An LWN security-update table came to 8,860 tokens against a 6,512-token estimate cap, the model rejected it, and context-length errors are dead-lettered on the first attempt. The item has no summary, and Re-enrich repeats the same prompt and fails the same way.
- **`Y-01` (Minor):** the restore runbook's commands only work with `.env` loaded into the host shell.
- **`Y-03` (Minor, owner-reported):** an existing feed's category can't be changed from the Feeds tab.
- **`Y-02` (Nit):** `install-client` says "running" before the runner listens.
- **`Y-04` (Nit, owner-reported):** a category or feed view can't be narrowed to unread.
- **`Y-07` (Nit, owner-reported):** the feed tables show the configured poll interval, not when a feed is actually polled (Phoronix's `max-age` turns "60" into about 3 h).
- **`Y-08` (Nit, owner-requested):** the restore drill checks only `feeds`, `items` and `devices`, so a dump that lost the `1d`/`1e` tables would still pass.
- **Not findings:** §3a records owner questions and observations (Google News feeds, the Spain split and its options, `Cache-Control` behaviour, the Ollama relay, the upgrade backfill commands, nginx buffering). §3b records two owner ideas for later phases, `FD-1` (per-category interest profiles) and `FD-2` (podcasts). Neither is for Antigravity to implement now.

**Recommendation for the fix pass (Antigravity, `address-review-findings`):**

1. **`Y-05` first.** Ship the duplicate-body check and the embedding and prompt gate together, with the recorded Register-style fixture. Include the repair of items already affected: the 9 Register items still hold the sidebar text as `ok` and need downgrading to `fallback_rss`, re-embedding, re-clustering and re-enrichment. The owner's 8 splits must survive the repair, so the `cluster_exclusions` rows are respected. This changes the extraction contract, so update [`1a`](../design/1a-backend-ingestion-and-security.md) (the `extraction_status` rules for `extract_content`), [`1e`](../design/1e-deduplication-and-clustering.md) §5.1 (embedding input) and `data-model.md` (items) in the same commit.
2. **`Y-06` next.** It's a one-line pool setting plus a test; the optional single retry is a separate path with its own revert check. Both are in the critical `SafeHttpClient` module, so the ≥ 90% gate applies.
3. **`Y-01`, `Y-03`, `Y-02`.** Small script, doc and UI changes. It's worth adding the upgrade backfill commands from §3a to the restore runbook while `Y-01` is open.
4. **`Y-04` and `Y-07` option 1.** UI-only, no schema change. **Owner decision (2026-11-29):** the `Y-04` read-state filter defaults to `All`. `Y-07` is limited to option 1, with no schema change (owner decision, 2026-11-29); options 2 and 3 are deferred.

5. **`Y-08`.** A script change plus a test; it can go with `Y-01`, since both touch the restore path.

Every fix needs a regression test shown to fail with the fix reverted, and `make check` green, before the review is marked `Addressed`. Claude then runs `verify-review-resolution`.

| Severity | Findings |
| :--- | :--- |
| Blocker | — |
| Major | `Y-05` (found live) |
| Minor | `Y-01`, `Y-03` (owner-reported), `Y-06` (owner-reported symptom), `Y-09` (found live after approval), `Y-10` (owner-reported, 2026-11-30) |
| Nit | `Y-02`, `Y-04` (owner-reported enhancement), `Y-07` (owner-reported enhancement), `Y-08` (owner-requested) |

---

## Session log

Times are MST.

- **11:19 — Owner decisions:**
  - restore the Nov-27 backup to test the upgrade;
  - run the worker in daemon mode, since the 1a–1c test already covered cron;
  - link Ollama to the containers through a no-sudo relay on the Docker bridge (see §3a).
- **11:23 — `make setup --non-interactive --worker-mode daemon --lan-host 10.0.0.64 --skip-pair`**: exit `0` in 41 s. The old 1a–1c `.env` was moved aside as `.env.1a-1c`. The new `.env` is mode `0600`; `ALLOWED_HOSTS` / `CORS_ALLOW_ORIGINS` include `10.0.0.64:8080`; `WORKER_MODE=daemon`, `COMPOSE_PROFILES=daemon`. The health check passed through `web`. The only warnings were from the build (`buildx` missing, pip running as root, the Vite chunk-size notice).
- **11:24 — Ollama relay:** a user `systemd` unit, `smartrss-ollama-relay.service`, runs a Python TCP relay that listens on `172.17.0.1:11434` and forwards to `127.0.0.1:11434`. From the `api` container, `host.docker.internal` (`172.17.0.1`) returned `/api/version` → `0.40.18`.
- **11:25 — Production restore runbook** (README "Production Restore Runbook"):
  - `stop api worker`, then `dropdb` / `createdb`. `pg_restore` took 0.47 s, exit `0`. Restored: `alembic_version = 0002`, 10 feeds, 1,164 items, 2 devices, `instance_epoch` `9dfefb19…`. The runbook commands only worked with the variables expanded inside the containers (`Y-01`).
  - `rotate-epoch`: `9dfefb19…` → `63a0ed15…`.
  - `devices list`: the two 1a–1c devices (`setup-cli`, `Ubuntu Test`) are active. Neither was revoked.
  - `db migrate`: `0002 → 0003 → 0004 → 0005` in 1.8 s. It printed "default prompts added: 0", which is expected: migration `0004` itself seeds the 2 `prompt_configs`, and 1 `interest_profiles` row exists.
  - After `0003`'s re-canonicalization (`E-12`), **0 of 1,164** items still carry `at_medium` / `at_campaign`. Item states: 46 `unread`, 119 `read`, 999 `expired`. `pgvector` is 0.8.7.
- **11:26 — LLM enabled:** `LLM_BASE_URL=http://host.docker.internal:11434`, then `make up`. `/api/v1/health` returned `ok`. `smartrss llm health` returned `ok` for chat and for embeddings. The worker's startup logs `llm_startup_health` and `embed_startup_health` both show `ok`.
- **11:26 — Upgrade backfills:**
  - `cluster backfill --scope working-set`: 167 eligible, 165 enqueued, 2 already active.
  - `llm backfill --state unread`: 71 eligible, 50 enqueued, 21 already active.

  Cluster backfill jobs carry `chain_enrich=False` (`cluster_item.py:1550`), so on an upgrade both commands are needed. Clustering was enqueued first so that duplicates could inherit an enrichment instead of being enriched separately.
- **11:27 — Client:** `make install-client API_ORIGIN=http://localhost:8080` (an update over the Nov-26 `1c` install): exit `0` in 7.5 s, "installed and running". The first request immediately afterwards failed to connect; the second got `200` (`Y-02`).
- **11:27 — Pipeline snapshot, 1 minute after start:** 9 `poll_feed`, 32 `extract_content` and 32 `cluster_item` jobs `done`; 6 `enrich_item` done and 1 running; 165 cluster backfill jobs queued. 32 `item_embeddings`; 29 clusters, 2 of them with more than one item. 0 `semantic_pending` items. No errors in the worker log.
- **11:28 — The pre-restore `1c` client re-synced on its own** (`Ubuntu Test`, `b2ee5bc6…`, the same browser profile, now on the updated client build). Its old token was valid in the restored database, and the rotated epoch made it re-bootstrap (`GET /sync/bootstrap?limit=500` → `200`, 1.2 MB), with no re-pairing. In the same second, it pushed **48 `item_set_state` mutations whose `client_timestamp` is 2026-11-27 13:59–14:03 MST**, just after the 13:58 backup. All 48 were `applied`, with `effective_timestamp = client_timestamp`. So the user's reads after the backup were restored. The server alone can't show whether these were entries still waiting in the outbox or re-sends of mutations the old server had already acknowledged; the outcome is correct either way.
- **11:29–11:35 — Live reading on this host:** 32 more `item_set_state` mutations, all `applied`.
- **11:38:46 — Pairing a second host from the UI:** in Settings & Devices on the localhost client, `POST /auth/pairing-codes` → `201`, for device "andorra".
- **11:42:52 — Second host paired:** andorra (`10.0.0.187`, a Chromium browser, the LAN `web` client at `http://10.0.0.64:8080`, `platform=web`): `POST /auth/pair` → `200`, then bootstrap → `200` (1.23 MB, a single page). The working set (unread, starred, and items read in the last 14 days) is under the 500-item page limit. Nginx logged one `[warn] an upstream response is buffered to a temporary file` for that bootstrap (§3a).
- **11:44:56 — Both clients caught up:** the last `sync/pull` from each client (`10.0.0.187` and `172.18.0.1`, the localhost runner) used `since_seq=1984`, which equals `sync_state.current_seq`. No 5xx responses and no tracebacks in the `api` / `web` logs. The 3 `GET /devices` → `401` are the intended pre-pairing probe (`U-17-F1`).
- **11:44:56 — Pipeline after 18 minutes:**
  - Every `cluster_item` job (197) and `enrich_item` job (78) for this session is `done`, with 0 dead letters.
  - **Clustering:** 167 live clusters, 20 of them with more than one item (largest: 5 items). 0 working-set items without a cluster, and 0 `semantic_pending`.
  - **Enrichment:** 32 items `completed` and 46 `skipped`. The skips are the design rule at `enrich_item.py:620`: enrichment at priority `≥ 50` is skipped for items that are no longer `unread`. The replayed and live reads had already marked every item read.
  - **Item states:** 0 `unread`, 197 `read`, 999 `expired`. The upgrade-plus-replay sequence left **no unread items**, so testing the reading UI needs fresh items (from the next polls) or items marked unread by hand.
- **11:46:32 — The owner re-ran `make install-client API_ORIGIN=http://10.0.0.64:8080` on loveland.** This switched the paired localhost client from `http://localhost:8080` to the LAN address. The runner restarted with the new origin. The tab that was already open kept pulling from the *old* origin, the same server (`172.18.0.1`, at 18:47:05 and 18:48:05 UTC), until it was reloaded. That is correct: its token only goes to the origin it was paired with.
- **11:49:00 — Server-address change confirmed (`U-08` guard):** after the reload, the client showed the "Server address changed … Sync paused; no token sent" banner, and the owner clicked **Confirm — Same Server**. The first request from the new origin (`10.0.0.64`) was the `GET /devices` probe, then `sync/pull?since_seq=1984` → `200`. The pairing, the cursor and the local database were all kept, with no re-bootstrap and no re-pairing. No Host-header or CORS rejections; `Ubuntu Test` `last_seen_at` is 11:49:00.
  - **The startup probe still runs twice per page load:** 2 × `GET /devices` → `401` within 1 ms at 18:43:06 (andorra) and 18:49:00 (loveland). This is the 1a–1c §3a observation, still present.
  - **andorra stopped pulling after 11:46:06** (its last `sync/pull` and its `last_seen_at`). The pulls before that ran every 60 s. To check with the owner whether the andorra tab was closed or hidden.
- **11:50:06 — andorra's LAN tab reopened.** The owner had closed it at about 11:46, which explains the gap in pulls. After reopening, it went through the normal startup sequence (`client-config.json`, `health`, the double `devices` probe) and pulled at `since_seq=1984` every 60 s.
- **About 11:55 — The owner asked how andorra works away from the LAN.** Only the localhost runner (`:4180`) works detached. The LAN `web` client is served by the server, and `127.0.0.1:4180` on loveland isn't reachable from other hosts by design.
- **About 11:58 — The owner thought `make install-client` had run on andorra, but `localhost:4180` there showed nothing.** andorra didn't have `nodejs`/`npm` or `docker.io` installed. The 11:46:32 run that the owner remembered had actually run on loveland, and succeeded there. To check the installer's failure path, I ran the read-only `check-prereqs.sh --mode client` on loveland with node, npm and docker hidden from `PATH`. It exited `1` before writing anything, naming each missing command and its `apt` package. The `--from-docker` path checks for Docker the same way. The owner remembered the install as not obviously failing, but this test found no failure that goes unreported. Not raised as a finding.
- **12:01:21 — andorra's localhost runner paired** as a separate device, "andorra (localhost runner)": `POST /auth/pair` → `200`, bootstrap → `200`. It has its own pairing, separate from andorra's LAN `web` pairing (each origin has its own IndexedDB).
- **12:03 — Devices:** 3 active clients, plus 1 stale token:

  | Device | Platform | Paired | Last seen | Client |
  | :--- | :--- | :--- | :--- | :--- |
  | `Ubuntu Test` | ubuntu | 11-26 02:26 | 11-29 12:03 | loveland, localhost runner (now via `10.0.0.64:8080`) |
  | `andorra` | web | 11-29 11:42 | 11-29 12:02 | andorra, LAN `web` (`http://10.0.0.64:8080`) |
  | `andorra (localhost runner)` | ubuntu | 11-29 12:01 | 11-29 12:01 | andorra, localhost runner |
  | `setup-cli` | ubuntu | 11-26 02:15 | 11-26 04:31 | Stale: the token from the 1a–1c `curl` setup, unused for 3 days |
- **12:04:52 — The owner revoked the stale `setup-cli` device from the UI** (Settings & Devices on loveland's runner): `POST /devices/61d5dae2…/revoke` → `200`, and `devices.revoked_at` is set to 12:04:52. The other 3 devices are unaffected and still syncing. Revoking writes no `sync_changes` row (`current_seq` stayed at 1984), as expected: devices aren't part of the sync surface.
- **12:09–12:13 — Cross-client consistency (category change):**
  - **12:09:16:** the owner created category "News" (`sync_changes` seq 1985, `category upsert`).
  - **12:12:35:** from loveland's runner, through the reading-pane **Feed Actions ▾** menu (see `Y-03`), the owner moved "BBC News" into it. `feed_set_field(category_id)` → `applied`, with `field_updated_at.category_id` set to the client timestamp `19:12:35.818Z`. Seq 1986, `feed upsert`; `current_seq = 1986`.
  - **Propagation** (from the `web` access log; the two andorra clients share `10.0.0.187`, and only the cross-origin runner sends CORS preflights):

    | Client | Pulled the change | Request |
    | :--- | :--- | :--- |
    | loveland runner | 12:12:36 | Right after its push: `since=1985` → 1,014 B, then `since=1986` |
    | andorra LAN `web` | 12:13:20 | Its next 60 s pull, 44 s later: `since=1985` → 1,014 B |
    | andorra runner | 12:13:29 | `since=1984` → 1,285 B: the category and the feed in one page |

    All three then pulled at `since=1986` with empty 208 B responses. None re-bootstrapped. andorra's runner hadn't pulled between about 12:01 and 12:13, so it was still at 1984; that fits a hidden or backgrounded tab, not yet confirmed with the owner.
- **12:15–14:15 — New feeds, new items and clustering** (checked at 14:14):
  - **New feeds:** from 12:15 to 12:17 the owner made 7 `feed_set_field` edits and added three News feeds: Reuters at 12:20:22, NPR at 12:21:20 and ProPublica at 12:22:21. Reuters is a Google News search feed: `news.google.com/rss/search?q=when:24h+site:reuters.com`.
  - **Arrivals:** 169 items arrived, all in those three feeds except 1 from Ars Technica.

    | Feed | Poll | Kept | Expired at insert |
    | :--- | :--- | ---: | ---: |
    | Reuters | 12:20:23 (first) | 10 | 90 |
    | NPR | 12:21:20 (first) | 10 | 0 |
    | ProPublica | 12:22:21 (first) | 10 | 10 |
    | Ars Technica | 12:29:57 | 1 | 0 |
    | Reuters | 13:20:28 | 38 | 0 |

    The 100 expired at insert are the first-import cap working as designed: `backfill_cap` = 10 keeps the newest 10, and the overflow is stored as `expired` history with `expired_at = fetched_at`. The 38 Reuters items at 13:20 are new URLs, titles and content hashes (no duplicates), but 36 of them were published *before* the 12:20 first import, as far back as Nov 28 13:26 (see §3a).
  - **Pipeline:** 69 `extract_content`, 69 `cluster_item` and 72 `enrich_item` jobs done, plus 24 `poll_feed` and 2 `expire_items`. There are no failed or dead-letter jobs. The 5 jobs queued or running belong to the poll in progress at 14:15.
    - Extraction: `ok` for NPR, ProPublica and Ars. All 48 Reuters items fell back to `fallback_rss`, because their links are Google News redirects.
    - Enrichment: all completed. Average latency was 4.5 s for Reuters, which had only RSS text, and 6–8 s for NPR and ProPublica. The one Ars long read took 27.6 s.
    - Clustering: 60 singletons, 5 `embedding_auto` and 4 `embedding_llm_confirmed`. 0 working-set items are unclustered and 0 are `semantic_pending`. There are 236 active clusters, 27 with more than one item, and the largest has 5.
  - **Clusters with new items** (similarity of the item that joined):

    | Story | Members | How it joined |
    | :--- | :--- | :--- |
    | Mike Love dies | BBC (old) + NPR | auto, 0.974 |
    | Spain's election | BBC (old) + NPR + Reuters | auto 0.891; LLM-confirmed 0.857 |
    | Israel unity-government talks | BBC (old) + Reuters + NPR | LLM-confirmed 0.849; auto 0.922 |
    | Migrants arriving in Crete | BBC (old) + Reuters | auto, 0.917 |
    | Qatar Grand Prix (pole, then race) | Reuters + Reuters | auto, 0.924 |
    | Smithsonian overhaul plan | ProPublica + ProPublica | LLM-confirmed, 0.846 |
    | COP31 and carbon capture | ProPublica + ProPublica | LLM-confirmed, 0.878 |

    Every group is the same story or event. Four of them link a new News feed with BBC items from before the restore. The two ProPublica pairs looked like false merges at first, but their summaries show each pair covers one story. I found no false merges.
  - **Relevance:** every Reuters item scored tier 1 (48 of 48). NPR averaged 1.4 and ProPublica 2.7. The rationales say "off-topic for a profile focused on engineering, systems programming, and developer tools": that's the global Interest Profile working as designed, but it's the wrong lens for News (see `FD-1`).
  - **Clients:** the loveland runner and andorra's runner (`10.0.0.187`) both pull every 60 s and both took the 14:15 changes (`since=2470`, about 17.7 KB each). `current_seq` is 2490. andorra's runner pushed 39 read marks from 12:31 to 14:09. The andorra LAN `web` device was last seen at 12:13:21, so that tab appears to be closed.
- **14:29–14:31 — Replacing the Google News "Reuters" feed** (see §3a):
  - **Feed choice:** I tested 14 candidate feeds from loveland. For each I checked that the feed loaded and that 3 articles extracted with `trafilatura`. The owner unsubscribed Reuters, whose 138 items stay as history, and added **The Guardian – World** (`theguardian.com/world/rss`) under News.
  - **First import (14:29:59–14:30:00):** 45 items; the newest 10 were kept and 35 expired at insert (`backfill_cap`). All 10 kept items extracted `ok`, averaging 3,710 characters, against 0 of 48 for the Google News feed. At 14:31, 9 were enriched (average 6.7 s, tier 1.1) and 1 was in progress. There were no errors.
  - **Clustering of the 10:** 4 joined items already on the server from other feeds:

    | Story | Other source | Similarity |
    | :--- | :--- | ---: |
    | United Fidelity Bank failure | NPR | 0.971 |
    | Swiss arms-export vote | BBC | 0.975 |
    | Thames Water "golden share" | Reuters, before its unsubscribe | 0.939 |
    | Spain election | the other Guardian Spain item | 0.889 |

    The other 6 are singletons.
  - **Spain election split into two groups.** The two Guardian Spain items formed their own cluster instead of joining the existing BBC + NPR + Reuters Spain cluster. The clustering logic did what it's designed to do; the LLM's yes/no check made the wrong call.
    - **Live results item.** "Spanish general election 2026: live results" scored 0.874 against that cluster, and that score was against its representative, the BBC explainer "Why Spain's election is so important". 0.874 is in the borderline band (0.81–0.88), so the LLM was asked whether they were the same story. It said `same_story: false`: *"Article A reports on the 2026 Spanish general election, while Article B describes a snap election occurring during Pedro Sánchez's eight-year tenure"*. That's a false negative: the explainer is about this same snap election. The item became a singleton.
    - **Rightwing-majority item.** "Spain's rightwing parties closing on parliamentary majority" scored 0.894 against the cluster's Reuters member, but only 0.856 against the BBC representative. Under anti-snowball's `min(sim_best, sim_rep)` rule (`J-11`) that cluster scored 0.856, while the new Guardian singleton scored 0.889. So the item auto-joined the Guardian item.
    - **Outcome:** two groups for one story. The UI has no way to merge clusters; only Split exists. The other borderline decisions in the log were reasonable rejections:
      - different Killington races;
      - Israeli and Jordanian court cases;
      - two Reuters headers with no details.
  - **Relevance:** the 9 Guardian items averaged tier 1.1, again "off-topic for … engineering, systems programming" (`FD-1`).
- **14:36–14:52 — Tech feeds added; first imports checked at 15:00:**
  - **Feeds:** the owner added 10 feeds:
    - Tech/AI: Nvidia blog, Ollama blog, Karpathy, Eugene Yan, ROCm blogs, MIT Tech Review AI, Interconnects.
    - Tech/General: Phoronix, The Register, Chips and Cheese.
  - **First imports:** every feed was `healthy`. Each kept 10 items, and 431 overflow items were stored as expired. All 100 kept items extracted `ok`. 99 were enriched, averaging 7–11 s each; the 100th, from Interconnects, was read before enrichment reached it, which is the expected skip. There are no failed jobs and the queue is empty.
  - **Relevance:** tier 4 for 66 items, tier 5 for 9, tier 3 for 14 and tier 2 for 10. The tier-5 items include Chips and Cheese deep dives on Zen 6, Oryon 3 and NVIDIA Olympus, the ROCm FP4 GEMM kernel post, and Karpathy. Unlike the News feeds, these are judged in the profile's own field, so the spread looks plausible.
  - **Clustering:** 87 singletons, 12 `embedding_auto` and 1 `embedding_llm_confirmed`. The reasonable groups are:
    - MIT Tech Review + Interconnects on open-source AI and Jensen Huang (0.899);
    - Eugene Yan's post + its conference version (0.899);
    - the Chips and Cheese Qualcomm Oryon series (0.935, 0.897);
    - the Chips and Cheese AMD Venice and Zen 6 interviews (LLM-confirmed, 0.846). They're borderline: one topic, two interviews.
  - **False merge:** one 9-item Register cluster joins unrelated articles. It's caused by boilerplate extraction: **`Y-05`**.
- **16:46:58 — `Y-05` workaround applied:**
  - **The change:** the owner unticked **Fetch full text** for The Register in Edit Feed on loveland. It went out as an online diff-only `PATCH /api/v1/feeds/{id}` → `200` (972 B), with no `sync_mutations` row. The server set `fetch_full_text = false` and `field_updated_at.fetch_full_text = 23:46:58Z`, and wrote seq 3698 (`feed upsert`).
  - **Propagation:** loveland pulled it in the same second (`since=3697` → 1,060 B), and andorra's runner 33 s later at 16:47:31 (1,060 B).
  - **16:48:41 and 16:48:54 — "Split from cluster" from loveland's grouped view.** The owner split 2 items out of the 9-item Register cluster: "Europe's AI sovereignty push" and "BOFH".
    - **Server:** both splits were `split_cluster` → `applied`, through `POST /sync/push` → `200`. For each split item the server:
      - created a new singleton cluster with `cluster_match_reason = 'user_split'`;
      - wrote one `cluster_exclusions` row pointing at the original cluster.
    - **Original cluster:** it dropped from 9 to 7 members (`updated_at` 16:48:54). Its representative was re-selected, so its title changed from "Europe's AI sovereignty push…" to "AI boom leaves network operators waiting…".
    - **Sync changes:** each split wrote exactly 2: an `item upsert` for the split item and a `cluster upsert` for the *original* cluster (seq 3699–3702). The new singletons wrote no `cluster` events, as `1e` §4 `Q-5`/`J-09` specifies: only multi-item clusters sync.
    - **Propagation:** loveland pulled each change in the same second as its push (7,973 B and 9,837 B). andorra's runner caught up at 16:49:31 (`since=3698` → 17,201 B), 37 s after the second split.
    - **Remaining:** 7 items are still in the false cluster.
  - **16:50:59–16:51:38 — The rest split:** 6 more `split_cluster` mutations, all `applied`.
    - **Each of the first 5:** wrote an `item upsert` plus a `cluster upsert` for the original cluster (seq 3704–3715).
    - **The last one (16:51:38):** took the cluster from 2 members to 1 and wrote a **`cluster delete`** tombstone (seq 3717). That's the `J-09` "2+ → 1" rule.
    - **Server end state:** the original cluster row is kept as a singleton holding "Smartphone shipments…" (`deleted_at` null, 1 member), which is consistent with `Q-5`. The other 8 items are `user_split` singletons, each with one `cluster_exclusions` row. All 10 Register items are now singletons.
    - **Propagation:**
      - **loveland:** pulled after every push (6.3–12.2 KB per pull) and was at `since=3717` by 16:51:49.
      - **andorra's runner:** took 3703–3713 at 16:51:31 (37,842 B) and 3714–3717, including the tombstone, at 16:52:31 (16,275 B). It was caught up within 53 s of the last split.
    - **No re-bootstrap**, and `current_seq` is 3717.
- **16:56 — "Mark cluster read" on the Swiss arms-export cluster** (BBC + Guardian, loveland's grouped view):
  - **Before:** the BBC item had been read since 11:32:56. The Guardian item had been read at 14:35:15.
  - **16:56:02 (client 16:56:01):** an `item_set_state` on the Guardian item → `applied` (seq 3718). The next mutation counted it as unread, so this was probably the owner marking it unread to set up the test (not yet confirmed).
  - **16:56:11 (client 16:56:10):** `item_mark_bulk_read` (`enqueueMarkClusterRead` → `scope: "items"` with the cluster's member IDs, `outbox.ts:246-257`) → `applied` with `affected_count = 1`.
    - The Guardian item became `read`, with `read_at` and `read_state_updated_at` set to 16:56:10, the client timestamp (seq 3719).
    - The BBC item was already read and was left alone: no new `sync_changes` row, and `read_at` is still 11:32:56. That's the bulk read correctly skipping members already read.
  - **Propagation:**
    - **loveland:** pulled in the same second (4,904 B).
    - **andorra's runner:** at 16:56:31 it pulled `since=3717` → 4,904 B, with both changes in one page, 21 s after the action.
- **The cluster:** it stays a 2-item cluster (membership is unchanged), now with every member read.
    - **Caveat for `Y-05`:** split items are excluded only from the original cluster, and their bodies are still the shared boilerplate. If anything re-clusters them (a backfill, or re-extraction with the same text), they could auto-merge *with each other* into a new false cluster. The `Y-05` fix should therefore also repair items already affected, not only new ones.
  - **Next check:** no Register items have arrived since the first import. The next poll is due at 17:45:41; new items from it should be `fallback_rss` and should cluster on their RSS text.
- **17:07 — Feed Health shows 7 degraded feeds** (owner-reported). Each feed had exactly one `SSRFConnectionError: ReadError` and recovered on Poll Now. The cause is pooled connections in the daemon that never expire: **`Y-06`**.
- **17:46:02 — First Register poll with full text off:** `302` to `api.theregister.com`, then `200`; `health_state` healthy, `consecutive_errors` 0, so this poll didn't hit `Y-06`. **No new items:** the feed's newest entry (Sun 10:13 UTC) is already stored, and the Register publishes little at weekends. All 50 stored items predate the toggle. The 10 kept items are unchanged: 9 still hold the identical 2,637-character sidebar text as `ok` (the toggle only affects future items, so `Y-05`'s repair step still applies). Next poll 18:48. **Still to check:** the first new Register item (likely Monday UK morning) should be `fallback_rss` and shouldn't auto-merge with other Register items.
- **18:31 — Interim snapshot for the hand-off:** 1,687 jobs, all `done` (0 failed or dead-lettered). 352 clusters, 37 with more than one item; 0 `semantic_pending`. Items: 405 `read`, 1,565 `expired`, 0 `unread` (the owner has read everything). `current_seq` 3751. Since 11:28: 308 mutations, all `applied` (279 `item_set_state`, 10 `feed_set_field`, 8 `split_cluster`, 6 `item_set_starred`, 5 `item_mark_bulk_read`). 0 5xx responses or tracebacks in the `api` / `web` logs in the last 8 h. `Y-06` is still active: 21 of 135 polls failed since the restore (3 of 30 since 17:07), and The Guardian, Nvidia and NPR are `degraded` with one `ReadError` each.
- **18:50 — Session paused for the fix pass:** `docker compose stop worker web api db` (exit `0`; no job was running). `db-test` was left running for Antigravity's `make check`. The Ollama relay unit was stopped and then disabled at the owner's request, so nothing listens on the Docker bridge until the next session (`systemctl --user enable --now smartrss-ollama-relay.service`). Kept for the next session: the `smartrss_pgdata` volume, `.env`, and the verified 18:35 dump. The next session rebuilds with the fixes and migrates this database (`0005` → `0006`), so the `Y-05` repair can be checked on the 9 affected Register items. The clients on loveland and andorra stay installed; they'll show the server as unreachable until then.
- **After 18:50 — Offline reads queued on andorra (owner-reported):** after the server stopped, the owner read 7 items on andorra's localhost runner; they had synced to it before the stop. So the runner holds 7 offline `item_set_state` mutations in its outbox, which gives a real detached-client test across a server upgrade. **To check when the server comes back** (after the rebuild and the `0006` migration):
  - the 7 mutations push once, each `applied`, with `effective_timestamp` equal to its `client_timestamp`. The rule allows timestamps up to 90 days old (`domain/sync_merge.py:68-78`), so the gap is fine;
  - each item becomes `read` with `read_at` and `read_state_updated_at` equal to when the owner read it offline, not when the server received it;
  - loveland pulls the 7 read changes;
  - no re-bootstrap, because the epoch is unchanged (stopping isn't a restore) and the runner resumes from its stored cursor;
  - the outbox survives a runner restart or browser reload while it waits. If andorra is rebooted first, that also tests IndexedDB persistence;
  - if the `Y-05` repair re-enriches or re-clusters any of those 7, their read state must not go back to `unread`.

- **19:44:52–19:46 — Resumed after the fix pass (`main` at `37b2105`):** the owner re-enabled the Ollama relay, then ran `make up` (rebuilt `api` and `web`; all 4 containers healthy in 12 s), then `make migrate`: `0005 → 0006`, *"default prompts added: 0, boilerplate items repaired: 9"*.
  - **`Y-05` repair on production:** as on the scratch copy. The 9 Register items are `fallback_rss` with `extracted_text` `NULL`; "Unkernel" is still `ok`; all 8 `cluster_exclusions` rows and every `read` state survived; the 9 `cluster_item` repair jobs are `done` and each item is still a singleton; the forced re-enrichment is running (1 done, 1 running, 7 queued at 19:46).
  - **Offline replay on andorra's runner:** its 7 queued `item_set_state` mutations (client timestamps 18:48:49–18:49:05, just before the shutdown) were pushed at 19:45:31, 31 s after the server came back. All 7 were `applied`, with `effective_timestamp` equal to `client_timestamp`, and `read_at` and `read_state_updated_at` equal to the offline read times. No re-bootstrap (0 `bootstrap` requests in the `web` log). The checklist item is done; the runner wasn't rebooted while offline, so IndexedDB persistence across a restart wasn't exercised.
  - **Pre-migration window, a new finding:** between the new worker starting (19:44:57) and the migration, 10 `poll_feed` jobs failed in 1.5 s (19:44:59–19:45:00) with `psycopg.errors.UndefinedColumn: column items.extracted_body_hash does not exist`. Their feeds became `degraded`, but the job queue retried all 10 a minute later (19:46:00–19:46:03, after the migration) and every retry succeeded, so the feeds were back to `healthy` with 0 errors within about a minute. The API logged no errors, because no client happened to call it in those 1.5 s. Karpathy's `ReadError` dates from 18:45, before the shutdown, under the old pool code. The owner's Poll Now at 19:48:45 succeeded. At 19:49 all 23 active feeds were `healthy`. **`Y-09`**.
  - **`Y-06` measurement:** polls from 19:46 onwards are on the fixed pool; these 10 schema failures and the pre-shutdown `ReadError` must be excluded from the failure rate.
- **About 19:53 — andorra's localhost runner updated in place:** the owner ran `git pull` (`cd088ae → 37b2105`), then `make install-client API_ORIGIN=http://10.0.0.64:8080`, on andorra. It built with npm and printed "installed and running" only once the runner was listening (`Y-02`, now on a second host). The runner kept its pairing, IndexedDB and cursor: pulls carried on at the same epoch with no re-bootstrap and no re-pairing (`last_seen_at` 19:54:31).
  - **`npm audit` during the install:** 7 vulnerabilities (2 critical). All are in dev and test tooling (`vitest`, `tinypool`, `@vitest/mocker`, `@vitest/coverage-v8`, `glob`, `minimatch`, `test-exclude`); `npm audit --omit=dev` finds **0** in the runtime dependencies shipped in the client bundle. Not a finding; a `vitest` upgrade is routine maintenance (§3a).
- **About 19:58 — Owner-verified UI fixes on the updated clients:**
  - **`Y-04`:** the Unread / All filter in category and feed views works.
  - **`Y-03`:** Edit Feed has a Category field.
  - **`Y-07`:** the Last polled and Next poll columns appear, with the Deferred flag, in Feeds & OPML and in Feed Health.
  - **loveland's runner:** reinstalled the same way (`make install-client`, from `main`). Its build is byte-identical to andorra's (`main-0sa-MFc-.js`, `main-Dzrfkmyf.css`), so the client build is reproducible across the two hosts. Its tab wasn't open at 19:59 (last seen 18:28); it should resume from its stored cursor without a re-bootstrap.
- **2026-11-30 13:50 UTC — Enrichment failure on an overlong prompt (owner-reported):** the reader showed *"AI enrichment failed … LLM context/batch length exceeded (HTTP 400): request (8860 tokens) exceeds the available context size (8192 tokens)"* on LWN's "Security updates for Monday" (17,758 bytes of extracted text, mostly a Markdown table of advisory IDs, package names and dates). It's the only failed enrichment among 344 current ones. **`Y-10`**. The owner chose **not** to raise `LLM_NUM_CTX` as a workaround, so the item stays failed until the fix lands.
- **2026-11-30 08:20–08:30 MST — Final checks and close-out:**
  - **`Y-06`:** since 19:46 there were 282 `poll_feed` runs in daemon mode, and all 282 succeeded (163 `fetched`, 119 `not_modified`). No poll job has a `last_error`. Before the fix it was 23 failed of 141 (about 16%). All 25 feeds `healthy`.
  - **Pipeline overnight:** 282 polls, 133 `extract_content`, 141 `cluster_item`, 146 `enrich_item` and 12 `expire_items` jobs `done`; the only failure is `Y-10`'s LWN item. 2,090 items (450 `ok`, 1,640 `fallback_rss`), 361 enrichments `completed` and 1 `failed`.
  - **`Y-05` guard in production:** the two remaining groups of `ok` items with identical extracted text are BBC posting the same canonical URL twice, which the fix deliberately leaves alone. No new boilerplate groups appeared overnight.
  - **Clustering:** 48 multi-item clusters. The largest has 12 members, all coverage of the Spanish election from the Guardian, BBC and NPR, so it's genuine.
  - **Clients:** loveland's reinstalled runner ("Ubuntu Test") was seen again at 07:20 MST, and andorra's runner at 08:25. There were 948 `sync/pull` calls and 0 `sync/bootstrap` calls in the `web` log since the restart, so both runners resumed from their stored cursors.
  - **Shutdown:** the `api`, `worker`, `web` and `db` containers were stopped and removed, keeping the database volume and `backups/`. `db-test` was left running for Antigravity's `make check`. The Ollama relay was stopped and disabled, and host Ollama was left alone.

---

## 1. Major

### Y-05 — Boilerplate passed off as article text produces wrong summaries and merges unrelated articles into one cluster (found live, 2026-11-29)

- **Where:**
  - `backend/src/smartrss/worker/stages/extract_content.py:295`: the only success test is `len(text.strip()) >= MIN_EXTRACTED_CHARS` (100).
  - `domain/clustering.py:144`: `build_embedding_input` uses the title plus the first 1,500 characters of the body.
  - The `1e` §5.4 anti-snowball check: `min(sim_best, sim_rep)`.
- **What happened (verified from live data, 14:38):**
  - **Extraction:** for 9 of the 10 kept items from The Register (`theregister.com/headlines.atom`), extraction returned the *same* 2,637-character block, identical by `md5`. It's a sidebar list of headlines ("AI - UK government rejects national consultation on AI datacenters …"), not the article. The tenth item ("Unkernel and Trynix…", 10,472 characters) extracted correctly. All 9 were stored as `extraction_status = 'ok'`. Their `content_hash` values differ only because the hash includes the title.
  - **Enrichment:** the summaries describe the sidebar, not the article. For example, "BOFH: I've started, so I'll blame someone else" got the TL;DR *"The Register's latest roundup covers UK AI policy rejection, a critical SQL injection in India's e-gov platform…"*. Its relevance tier and tags come from the same wrong text.
  - **Clustering:** 8 of the 9 auto-merged (`embedding_auto`, 0.889–0.950) into **one cluster**, with the 9th as its seed. The topics have nothing in common: smartphone shipments, BOFH, a bus display, Europe's AI sovereignty, a network-operator backlog, Birmingham's Oracle bill, UK AI datacentres, a Lloyds app outage and quantum computing.
  - **Why anti-snowball didn't stop it:** every member's body is identical, so `sim_rep` is as high as `sim_best`.
  - **What the reader sees:** in grouped view, 9 unrelated articles hide behind one header. "Mark cluster read" would mark all 9 read. The only way back is 8 separate Splits.
  - **Scope:** a database-wide check found no other feed with identical extracted text across different URLs. My earlier feed-selection probe had already shown the symptom without my spotting it: two Register articles both extracted to 2,637 characters.
- **Why Major:**
  - The failure is silent and corrupts three outputs at once: the summary, the relevance and the cluster membership.
  - The cluster defence designed for this case (`J-11`) can't detect it.
  - The class is general, not specific to one site. Any page where the extractor picks up a shared block instead of the article triggers it: related-headline rails, consent or cookie walls, paywall prompts ("Subscribe to continue reading"), or bot-challenge pages. A paywall prompt is common across news sites, and the owner can't see the problem without opening each article.
- **Suggested fix (invariant: extracted text that isn't specific to the item must never be treated as the item's content, for enrichment or for clustering):**
  1. **Detect cross-item duplicate bodies on extraction.** Hash the normalised extracted text (title excluded). If the same body hash already exists for a *different* `canonical_url` in the same feed (or on the same site) within the cluster window, store this item as `fallback_rss`, not `ok`, and also downgrade the earlier holder of that hash. Fall back to the RSS summary, which for The Register is about 1.8k characters of real per-article text (§3a probe).
  2. **Keep it out of the pipeline even if it slips through.** `build_embedding_input` and the enrichment prompt should only use the body for items whose extraction passed the check. Re-run cluster assignment and enrichment for items that are downgraded after the fact. The cluster stage already has single-item move and repair paths for this.
  3. **Optional, cheaper first step:** add a per-feed or per-domain counter of "identical extraction". It would show up in Feed Health so the owner can switch that feed to `fetch_full_text = false`.
- **Tests:**
  - **Integration:** two items from one feed with different URLs, where recorded HTML fixtures extract to the same sidebar text. Assert that both end up `fallback_rss`, that neither embeds the shared body, and that they don't auto-merge into one cluster.
  - **Unit:** the body hash ignores the title and normalises whitespace.
  - **Regression fixture:** a recorded Register-style page with the headline rail.
- **Workaround for now:** untick **Fetch full text** for The Register in Edit Feed (`FeedManagerView.tsx:494`). Its RSS summaries are substantive. That only affects new items: the 9 already merged stay merged with wrong summaries until they're split one by one in the UI or re-extracted and re-enriched.

## 2. Minor

### Y-01 — The production restore runbook only works if `.env` is loaded into the host shell

- **Where:** `README.md`, "Production Restore Runbook", steps 2 and 3.
- **What happens:** The steps use `"$POSTGRES_USER"`, `"$POSTGRES_DB"` and `"$DATABASE_URL"`, which the host shell expands. `.env` is read by Docker Compose, not by the shell, and the guided `make setup` doesn't export it. So pasting the steps does the following:
  - `docker compose exec -T db psql -U "" -d ""` → `FATAL: role "root" does not exist`, and the same for `dropdb`, `createdb` and `pg_restore`;
  - `smartrss db rotate-epoch --database-url ""` → `Either --database-url or --database-url-env is required`.
- **Impact:** During a real restore the operator has to work around this under pressure, and step 3, rotating the epoch before serving traffic, is the one most likely to be skipped. Nothing is damaged: every command fails safely, and `dropdb` fails before dropping anything.
- **Reproduced:** 2026-11-29 11:25. Both commands were run literally, with harmless arguments.
- **Suggested fix:** expand the variables inside the containers:
  - `docker compose exec -T db sh -c 'dropdb -U "$POSTGRES_USER" --if-exists "$POSTGRES_DB"'`, and the same for the other `db` commands;
  - `docker compose run --rm api smartrss db rotate-epoch --database-url-env DATABASE_URL`.

  Alternatively, add a `make restore DUMP=…` target. Either way, add a docs test that runs the runbook commands with `set -u` in a clean environment.

### Y-03 — An existing feed's category can't be changed from the Feeds tab (owner-reported, 2026-11-29)

- **Where:** `frontend/src/components/feeds/FeedManagerView.tsx:39-134`, the Edit Feed dialog (`openEdit` / `submitEditPatch`). It edits only `title`, `feed_url`, `poll_interval_minutes`, `fetch_full_text` and `curation_instructions`.
- **What happens:** The owner opened the Feeds & OPML tab, chose "BBC News" → Edit, and found no category field. "Add feed" and "Import OPML" both have a category picker. The only way to change an existing feed's category is the **Feed Actions ▾** menu in the reading pane (`ReadingPane.tsx:243-256`, `quick-feed-category-select`), which appears only while one of that feed's items is open. The CLI has no command for it either: `smartrss feeds` offers only `list` / `add` / `import-opml` / `export-opml`.
- **Impact:** `FR-FEED-01` ("organize feeds into categories") is met, but the control is hard to find. A user re-filing feeds after an OPML import has to open one item per feed. The backend already supports the change: `PATCH /api/v1/feeds/{id}` takes `category_id` (`api/routes/feeds.py:183-262`, with validation and LWW stamping), and the offline `feed_set_field` mutation handles `category_id` too.
- **Suggested fix:**
  - Add a Category `<select>` to the Edit Feed dialog, including "Uncategorized". Keep `U-21`'s rule that a `PATCH` sends only the fields the user changed, so `category_id` is sent only when edited. Show the current category in the feed list.
  - Optionally, add `smartrss feeds set-category <feed> <category|--none>`, which would also suit headless re-filing.
  - **Test:** a `vitest`/RTL case where editing only the category sends `{category_id}` and nothing else, and editing the title doesn't send `category_id`.

### Y-06 — In daemon mode about 1 in 5 feed polls fails with `ReadError`, flapping feeds to `degraded` (owner-reported symptom, 2026-11-29)

- **Where:**
  - `backend/src/smartrss/security/safe_http.py:334-339`: `SafeTransport` builds `httpcore.AsyncConnectionPool(max_connections=20, max_keepalive_connections=10, …)` with **no `keepalive_expiry`**. httpcore 1.0.9 defaults that to `None`, so idle connections never expire. httpx's own default transport uses 5 s.
  - `cli.py:257`: the daemon holds one `SafeHttpClient` for its whole life.
  - `poll_feed`: no in-poll retry for a transport error.
- **What happens (found from live data and code reading; the stale-socket mechanism wasn't reproduced in isolation):**
  - **Symptom:** the owner saw "half a dozen degraded feeds" in Feed Health that recovered on "Poll Now". At 17:07, 7 feeds were `degraded`: BBC, NPR, Nvidia, Eugene Yan, Karpathy, Ollama and ROCm. Each had `consecutive_errors = 1` and `last_error = "SSRFConnectionError: ReadError: "`.
  - **Failure rate since the restore:** `stage_metrics` shows **18 of 105 polls failed (17%)**, against **2 of 287 (0.7%)** in the 1a–1c period, which used cron mode (a new process and client each run).
  - **The pattern fits a reused stale connection, not the remote sites:**
    - The failures fall on 11 different feeds.
    - 15 of the 18 failed in **39–225 ms**, too fast for a server-side problem on a new connection.
    - The other 3 were all TLDR, each hitting the 20 s read timeout (about 20,045 ms). That's probably the same stale socket hanging instead of being reset.
    - **Every** failure came right after a successful poll of the same feed, **55–66 minutes** earlier: one poll interval of idle keep-alive.
    - Each failed feed succeeded on its next poll or on "Poll Now". The failed connection is dropped from the pool, so the next request opens a new one.
    - Other feeds polled successfully in the same minutes.
  - **Likely mechanism:** a connection kept for an hour is silently dropped by a NAT or a server idle timeout without a FIN, so httpcore's idle check still thinks it's usable. The reused socket then fails on its first read.
- **Impact:**
  - Feed Health flaps and is misleading; the owner is prompted to "fix" feeds that aren't broken.
  - New items from a failed feed are delayed by one poll interval (60 min). That works against the "raw items within 2 minutes" spirit for anything published just before a poll.
  - With bad luck, a feed whose consecutive polls each hit a stale connection would count toward `BROKEN_ERROR_THRESHOLD = 5`.
  - `extract_content` uses the same client, but it re-queues on transient errors (`TransientExtractionError`). No full-text feed shows a `fallback_rss` item since the restore, so the visible damage so far is limited to polling.
- **Why Minor:** no data is lost, and it recovers by itself. But it affects every daemon-mode deployment, which `make setup` recommends by default.
- **Suggested fix (invariant: a long-lived worker never sends a request on a pooled connection that has been idle longer than a short, bounded expiry, and one stale-connection failure on an idempotent GET doesn't count as a feed error):**
  1. Pass `keepalive_expiry` to the `AsyncConnectionPool` in `SafeTransport`, using httpx's 5 s default or at most about 30 s. Name it as a constant next to the pool limits.
  2. Optionally, in `SafeHttpClient.fetch`, retry a GET **once** on a new connection when it fails with `ReadError`, `WriteError` or `RemoteProtocolError` before any response bytes arrive. Every hop of the retry must still go through the same SSRF policy and pinning. Only a failure that persists should count toward the feed's health.
- **Tests:**
  - **Unit:** the `SafeTransport` pool has a finite `keepalive_expiry`, and an idle connection older than the expiry is not reused. Use httpcore's `AsyncMockBackend` or a stub backend that counts `connect_tcp` calls, with a patched monotonic clock.
  - **Integration or contract:** a stub stream that raises `ReadError` on the first read of a reused connection. Assert that `fetch` succeeds on a new connection and that `poll_feed` records `ok` with `consecutive_errors` unchanged.
  - **Revert check:** both tests fail with `keepalive_expiry` removed or the retry disabled.

### Y-09 — The documented upgrade starts new code before migrating, and nothing checks the schema version (found live after approval, 2026-11-29)

- **Where:**
  - `Makefile:98-101`: `up` builds and starts every service; it doesn't migrate.
  - `README.md:39-40`: the manual path is `make up`, then `make migrate`.
  - `scripts/setup-server.sh:349`: migrates through `docker compose exec api` after the stack is up.
  - The worker (`worker/runner.py`) and the API check nothing against `alembic_version` at startup or while running.
- **What happened (verified live, 19:44–19:46):** in the documented order, the rebuilt daemon worker started on the `0005` schema, while its ORM model already maps `items.extracted_body_hash` from `0006`. In the 1.5 s before `make migrate` finished, 10 `poll_feed` jobs failed with `UndefinedColumn` and marked 10 feeds `degraded`. The job retry about a minute later, after the migration, succeeded for all 10, so the visible effect lasted about a minute.
- **Impact:**
  - This time: 10 false `degraded` states for about a minute, which the job retry hid. It was harmless only because `make migrate` followed within seconds.
  - It happens on every upgrade that adds a column the code maps. Until now, `0003`–`0005` didn't show it, because the earlier upgrades in this test were done with the worker stopped (production restore runbook).
  - **If the migrate step is skipped, delayed or fails (inferred, not reproduced):** every job that loads `Item` fails. Polls count toward `BROKEN_ERROR_THRESHOLD`, so feeds go `broken` after 5. `extract_content` and `cluster_item` jobs use up their attempts and dead-letter. Every API route that loads `Item` (including `sync/pull`) returns `500`, so clients stop syncing.
- **Suggested fix (invariant: no process running a new code version claims jobs or serves database-backed requests while the database schema is older than that code's Alembic head):**
  1. **Make upgrading a single command that migrates first.** `make up` builds, starts `db`, runs `docker compose run --rm api smartrss db migrate`, and only then starts `api`, `worker` and `web`. `setup-server.sh` and the README follow the same order, and `make migrate` stays available for manual use.
  2. **Add a guard in the worker and the API.** At startup and on each loop iteration (cached for a few seconds), compare `alembic_version` with the head the code ships with.
     - **Worker:** when the schema is behind, log `schema_behind` (current and expected revisions), claim no jobs and don't count errors against feeds. Resume automatically once the migration lands.
     - **API:** `/api/v1/health` reports `schema: behind`, and database-backed routes return `503` (the client's retry path) instead of `500`.
     - When the database is *ahead* of the code (a rollback), say so in the log; whether that should also block is an owner decision.
- **Tests:**
  - an integration test: the database at `0005` with this code → the worker claims 0 jobs and `feeds.consecutive_errors` is unchanged; after `alembic upgrade head` it processes the queued jobs;
  - an API test: `/health` and a sync route return `schema: behind` and `503` while behind;
  - a script test: `make up` (or the `setup-server.sh` path) runs the migration before starting the worker, using the same stubbed-`docker` approach as `test_y01`.

  Each needs the usual revert check.
- **Workaround until fixed:** run `make migrate` straight after `make up`; the job retry covers a gap of a few seconds. For a slow or uncertain migration, stop the worker first: `docker compose stop worker && make up && make migrate`.

### Y-10 — Enrichment fails permanently when the real prompt is longer than the estimate allows (owner-reported, 2026-11-30)

- **Where:**
  - `backend/src/smartrss/llm/prompts.py:143-147`: `estimate_tokens` counts UTF-8 bytes ÷ 3.5. `truncate_head_tail_to_tokens` (`:179-191`) sizes the article with the same ratio.
  - `prompts.py:320-341`: the prompt budget is `effective_num_ctx − max_output_tokens − SAFETY_MARGIN_TOKENS (256) − RETRY_BUDGET_TOKENS (400)` = 6,512 estimated tokens at the default 8,192 / 1,024. The article gets whatever is left, up to `MAX_ARTICLE_CONTENT_TOKENS` (3,800).
  - `backend/src/smartrss/worker/llm_slot.py:655-668`: `LLMContextLengthError` is item-deterministic (Class 2), so it's a permanent dead-letter after 1 attempt. That's the `1d` design ([§4.3](../design/1d-llm-adapter-and-enrichment.md), `W-09`, test `1d-T10`).
  - `backend/src/smartrss/llm/adapter.py:589-627`: the estimate-drift check runs only on a successful response, so an overflow never logs `llm_prompt_token_estimate_drift` (0 in the last 24 h).
- **What happened (verified live, 2026-11-30 13:50 UTC):** LWN's "Security updates for Monday" (item `1c7563c5…`) has 17,758 bytes of extracted text, almost all a Markdown table (`| Debian | DLA-4949-1 | LTS | chromium | 2026-11-28 |` …). Pipes, advisory IDs, version strings and dates average far fewer bytes per token than prose. The builder kept the prompt within its 6,512-token estimate, but Ollama counted **8,860** (at least 36% over), which is above the 8,192 context even before the 1,024 output reservation. It returned HTTP 400, and the job was dead-lettered on its first attempt: `item_enrichments.status = 'failed'`, with no TL;DR, tier or tags.
- **Impact:**
  - Any article dense in digits, symbols, code, tables or non-Latin script can overflow. Security advisories, release notes and changelogs are typical, and those are the `release-notes` depth type the enrichment is meant to handle.
  - The failure is permanent and repeatable: **Re-enrich** rebuilds the identical prompt and fails the same way, so the user has no way to recover it short of raising `LLM_NUM_CTX` for every item.
  - The 656-token margin can't absorb a 36% estimate error on a 6,500-token prompt. Only a ratio of at most about 1.10 is tolerated before the reply reservation is eaten into.
  - Low rate so far: 1 of 344 current enrichments.
- **Suggested fix (invariant: an article never ends with no enrichment just because its text is too long for the context; length problems shrink the input instead of failing the item):**
  1. **Retry once with a smaller article, using the runtime's own count.** On `LLMContextLengthError`, parse the actual prompt size from the error body when present (`request (N tokens)` on Ollama and llama.cpp). Scale the article budget by `estimated ÷ actual`, less about 10% headroom, rebuild with the same head-and-tail truncation, and call again in the same job. If the body has no count, halve the article budget. Mark the result `prompt_truncated` or article-truncated as today, so the reader can show it.
  2. **Fall back rather than fail.** If the retry still overflows, or the article budget drops below `MIN_ARTICLE_CONTENT_TOKENS` (512), enrich from the title, metadata and stripped RSS summary only, marked truncated. Only an overflow with no article content at all (fixed sections alone too big) stays a failure, and that's already `PromptConfigOverflowError`, a slot-level configuration error.
  3. **Make the first estimate less optimistic for dense text.** For example, use fewer bytes per token when the share of digits, punctuation and non-ASCII characters is high, or ask the runtime to tokenise when it offers an endpoint (llama.cpp `/tokenize`). This reduces how often step 1 is needed; it's not a substitute for it.
  4. **Log the drift on overflow too.** Emit `llm_prompt_token_estimate_drift` (estimated vs actual) from the 400 path, so the estimator can be tuned from live data.
- **Design and docs:** this changes the `1d` error taxonomy. `LLMContextLengthError` becomes "shrink and retry, then fall back" for `enrich_item`, rather than an immediate permanent dead-letter. Update [`1d`](../design/1d-llm-adapter-and-enrichment.md) §4.3, §6.4 step 5 and the `1d-T10` row in the same commit. The borderline-cluster confirmation (`adapter.py:1172`) already falls back conservatively on the same error, and needs no change.
- **Tests:**
  - a unit test of the builder: with a recorded dense-table fixture (an LWN-style security table), a stubbed runtime that rejects with `request (N tokens)`, and the retry's article budget scaled down accordingly;
  - an integration test of `enrich_item`: the first call raises `LLMContextLengthError` and the second succeeds → `status = 'completed'`, truncated flag set, job `done` in 1 attempt;
  - an integration test: both calls overflow → a summary-only enrichment is stored (not `failed`), and the job isn't dead-lettered;
  - a test that the drift warning is logged on the 400 path.

  Each code path (retry, fallback, estimator if changed) needs its own revert check. `prompts.py`, `adapter.py` and `worker/llm_slot.py` are all in `CRITICAL_MODULES`, so the ≥ 90% gate applies.
- **Workaround until fixed:** raising `LLM_NUM_CTX` (for example to 16384) makes overflows rarer, at the cost of GPU memory. The owner chose not to do this (2026-11-30). The affected item stays failed and can be re-enriched once the fix is deployed.

## 3. Nit

### Y-02 — `install-client` reports "running" before the runner is listening

- **Where:** `scripts/install-client.sh`, the end of the install.
- **What happens:** The journal shows `Started → Stopping → Stopped → Started` within the same second, which is consistent with `enable --now` followed by `restart`. The script then prints "installed and running at http://localhost:4180" right away, and the first connection is refused.
- **Suggested fix:** start or restart the service once, then poll `http://localhost:<port>/` for up to about 5 s before printing the success message.

### Y-04 — A category or feed view can't be limited to unread items (owner-reported enhancement, 2026-11-29)

- **Where:**
  - `frontend/src/App.tsx:443-457`, the item-list scope filter.
  - `frontend/src/components/reader/ItemList.tsx:235-262`, the filter bar.
  - `frontend/src/types/ui.ts:29-34`, `ReaderScope`.
- **What happens:**
  - The read state is part of the *scope*, not a filter. Only the smart scopes apply it: Unread, Starred, All and Expired. A `category` or `feed` scope shows every non-unsubscribed working-set item, read and unread (`App.tsx:453-456`).
  - The filter bar offers only tier and depth, and appears only once enriched items exist (`hasEnrichedItems && !isSearchMode`).
  - So you can see "unread across everything" or "everything in News", but not "unread in News". That's also the view the sidebar's category unread badge (`Sidebar.tsx:118-148`) suggests you'll get when you click it.
  - With News at about 40–50 items a day, the list fills with items already read on another client; this was found during the live test.
- **Impact:** it's a workflow gap, with no data risk. It forces scrolling past read items, or using the global Unread view and scanning for the category.
- **Suggested fix (invariant: any category or feed view can be narrowed to unread, and that choice persists across sessions):**
  - Add a read-state filter to the filter bar: `Unread` / `All` / `Starred`. Apply it in the same `filtered` predicate for `category` and `feed` scopes, and hide it for the smart scopes, which already fix the state.
  - Keep it visible even before any item is enriched; it shouldn't depend on `hasEnrichedItems`.
  - Persist it in `UiPrefs`, as `smartrss_tag_filter` already does. **Default: `All`** (owner decision, 2026-11-29), so a category or feed view looks as it does today until the user narrows it; once changed, the persisted choice wins. Add a test that a fresh profile with no stored preference starts at `All`.
  - Check that the grouped cluster view counts and hides clusters the same way. A cluster with any unread member stays visible and shows only its unread members, or follows whatever rule the `1e` grouped view uses for the Unread smart scope.
  - The bulk "Mark all read" for a category already exists (`App.tsx:649-655`) and is unaffected.
- **Tests:** a `vitest` test for the list predicate (category scope plus Unread → only unread items from that category's subscribed feeds) and a component test that the filter persists and stays visible with no enriched items.

### Y-07 — The feed tables show the configured poll interval, not when a feed is actually polled (owner-reported enhancement, 2026-11-29)

- **Where:**
  - `frontend/src/components/feeds/FeedManagerView.tsx:394-410`, Feeds & OPML. Its columns are Title, Status, Health, Poll (min), Version and Actions.
  - `frontend/src/components/health/SystemHealthView.tsx`, Feed Health. Its columns are Feed, User Intent, Server Health, Errors, Last Error and Action.
- **What happens:**
  - **"Poll (min)" shows `poll_interval_minutes`, and Phoronix shows "60".** In fact the server polls it every 2 h 44 m to 3 h 12 m, because `domain/backoff.py:71-79` raises the interval to the site's `Cache-Control: max-age` (10,800 s). The owner noticed only because one feed updated while another didn't (§3a).
  - **Neither table shows the schedule fields `FeedOut` already returns** (`api/schemas.py:118-121`): `last_fetched_at`, `last_success_at` and `next_fetch_at`.
  - **The server doesn't store why a poll was deferred**, whether a `max-age` floor, a `429`/`Retry-After` backoff, or error backoff. The UI couldn't explain it even if it showed the time.
  - **Scope today, from a live check of all 23 active feeds at 17:25:**
    - Only Phoronix has a `max-age` above its interval (10,800 s, against a 60-minute interval).
    - Eugene Yan sends exactly 3,600 s.
    - The rest send none, `no-cache`, or short values: BBC 4 s, Nvidia 60 s, Latent Space, ProPublica and MIT Tech Review 300 s, NPR 530 s, LWN 900 s, ROCm 1,200 s.
    - Karpathy's `s-maxage=43200` is a shared-cache directive and is correctly ignored.
- **Impact:** a misleading display only; scheduling itself is correct and polite. But it hides real freshness costs: a Phoronix article published at 15:38 arrived at 17:20. It also leaves the owner unable to tell "deferred by the site" from "stuck" or from "backing off after errors" (compare `Y-06`).
- **Suggested fix (invariant: for every feed the UI shows when it was last polled and when it will next be polled, and flags a next poll that is clearly later than the configured interval). The owner scoped this pass to option 1 only (2026-11-29); options 2 and 3 are recorded for later:**
  1. **No schema change:** add **Last polled** and **Next poll** columns (relative times, e.g. "12 min ago" / "in 2 h 51 m") to Feed Health and to Feeds & OPML, from the fields already in `FeedOut`. Flag a row when `next_fetch_at − last_fetched_at` is clearly larger than `poll_interval_minutes`, by more than the jitter ratio.
  2. **Deferred (owner decision, 2026-11-29: no schema change in this pass). Small schema addition:** record the reason for the deferral on each poll, e.g. `feeds.next_fetch_reason ∈ {interval, cache_control, retry_after, error_backoff}`, plus the `max-age` value that applied. Show it as a badge or tooltip such as "Site asks ≤ 1 poll / 3 h". This touches the data model and `poll_feed`, so it needs a design note.
  3. **Deferred (owner decision, 2026-11-29). Optional, as a requirements decision:** a per-feed setting that polls at least every N minutes even when the site's `max-age` asks for less often.
- **Tests:**
  - a `vitest` case: a row whose `next_fetch_at` is 3 h after `last_fetched_at`, with a 60-minute interval, shows the deferred flag;
  - a `poll_feed` unit test for each reason value, if option 2 is adopted.

### Y-08 — The restore drill doesn't check the `1d`/`1e` tables (owner-requested, 2026-11-29)

- **Where:** `scripts/restore-drill.sh`. Both row checks use only `feeds`, `items` and `devices`: `COUNTS_SQL` (line 26), compared strictly only for a fresh dump (line 133), and the non-empty check (lines 139–146).
- **What happens:** the drill passed on 2026-11-29 18:35, and a manual restore of the same dump showed that all 21 tables did survive (§4). But the drill itself would also pass on a dump where `item_embeddings`, `clusters`, `item_enrichments` or `cluster_exclusions` were lost or empty. That could happen if the `vector` extension or a `vector` column failed to restore, or if `pg_dump` was run with a table filter. Those tables hold the costly-to-rebuild LLM output: re-embedding and re-enriching the working set takes hours of GPU time, and the owner's splits (`cluster_exclusions`) can't be rebuilt at all.
- **Impact:** the drill is the evidence that backups are usable (`NFR-OPS`). Since `1d` and `1e`, it no longer covers everything the milestones store.
- **Suggested fix (invariant: the drill fails unless every table whose loss would lose data restores with its rows, and the restored embeddings are usable):**
  1. Extend the counts to the `1d`/`1e` tables: at least `clusters`, `cluster_exclusions`, `item_embeddings`, `item_enrichments`, `item_tags`, `tags`, `interest_profiles` and `prompt_configs`, plus `categories` and `sync_changes`. Derive the list from one place rather than hard-coding it twice, for example a single SQL that returns `name=count` pairs for a fixed list, used for both the drill and the source.
  2. Keep the current rule that strict equality applies only to a fresh dump. For a reused dump, check that every table that is non-empty in production is non-empty in the drill database, not only the sum of three tables.
  3. Check that `vector` restored usably: `SELECT vector_dims(embedding) FROM item_embeddings LIMIT 1` returns the configured dimensions, and a `<=>` query runs, when `item_embeddings` is non-empty.
  4. Leave out tables that change constantly or that the drill doesn't need to compare exactly (`jobs`, `stage_metrics`, `pipeline_runs`). A live worker adds rows between the dump and the comparison, as it did here (1,689 against 1,690 `jobs`).
- **Tests:** no automated test of `restore-drill.sh` exists today (only manual drills). Add one, for example an integration test against the test PostgreSQL that runs the drill's verification step, so that a dump with an emptied `item_embeddings` (and, separately, `clusters`) fails the drill, and a full dump passes. The revert check: both cases pass again with the new checks removed.

## 3a. Owner questions / observations (not findings)

- **Connecting host Ollama without sudo.** The README offers two options. Binding `OLLAMA_HOST=<docker-bridge-ip>` means `127.0.0.1:11434` stops working for local tools and for `pytest -m live_llm`, because Ollama binds only one address. Using `ufw` needs root and a firewall that is already active. For this test, the owner chose a user-level relay that listens only on `172.17.0.1:11434` and forwards to `127.0.0.1:11434`, so nothing listens on `0.0.0.0`. If that becomes a supported option, the relay could ship under `deploy/` with its unit file.
- **The upgrade path isn't documented after a restore.** Restoring a pre-`1d`/`1e` dump and migrating leaves existing items unclustered and unenriched. The `1e` Q-4 working-set backfill runs from `scripts/setup-server.sh`, but on an empty database, before the restore. The restore runbook could end with `smartrss cluster backfill --scope working-set` followed by `smartrss llm backfill --state unread`, noting that cluster backfill doesn't chain enrichment.

- **Nginx spills each bootstrap to a temporary file.** A working-set bootstrap is about 1.2 MB, which is larger than nginx's default proxy buffers, so every bootstrap logs `[warn] … buffered to a temporary file`. It's harmless and only noise in the `web` log. Raising `proxy_buffers` / `proxy_buffer_size` for `/api/v1/sync/`, or lowering the bootstrap page size, would remove it.

- **Google News search feeds are a poor fit for the pipeline.** The Reuters feed (`news.google.com/rss/search?q=when:24h+site:reuters.com`) shows three problems, none of them a defect in SmartRSS:
  - **Older stories arrive as new.** Each fetch returns a rolling top-100 from the last 24 hours. Later polls therefore bring in stories that were published before the first import but weren't in its top 100. They arrive as unread, after the first-import cap has stopped applying: 36 of the 38 at 13:20.
  - **No full text.** Links are `news.google.com/rss/articles/…` redirects, so extraction falls back to the RSS text (48 of 48). That text is only an anchor tag and the source name, so enrichment works from the title alone.
  - **Cross-source dedup can't use the URL.** `canonical_url` is the redirect, not the reuters.com URL, so only embedding similarity can match these items with other sources. In this test it did.

  Possible follow-ups: document that a direct publisher feed is better, or resolve Google News redirect URLs on ingest. Resolving them would need the redirect to go through `SafeHttpClient`.

- **A borderline LLM false negative splits a story, and there's no way to merge it back.** This is a model-quality observation, not a defect; the 14:30 Spain election case is in the session log.
  - **What happened:** the borderline check compares the new item with the cluster's *representative*. Here that was a pre-election explainer, a weak stand-in for a story that later moved to live results. The LLM's rejection then led to a second cluster for the same story. Because `J-11` allows only single-item moves, the two clusters never merge.
  - **How rare:** this is the only false split among about 13 multi-source joins today.
  - **Options for the owner** to raise with the implementer if it keeps happening:
    - (a) Choose a representative that favours the most recent or most substantive member. Today `select_cluster_representative` (`domain/clustering.py:401`) ranks by highest relevance tier, then enrichment status, then extraction `ok`, then *earliest* `fetched_at`. With every News item at tier 1 (`FD-1`), the tie falls to the oldest member, which here was the pre-election explainer.
    - (b) For borderline cases, give the LLM 2–3 cluster members instead of only the representative.
    - (c) A Phase 2 "merge clusters" or "move to cluster" action that mirrors Split.

- **Why one feed updated while another waited (owner question, 17:21).** A Phoronix article appeared at 17:20 while The Register stayed on its 17:45 schedule. Both are working as designed:
  - **The Register:** it sends no `Cache-Control`, so it follows the 60-minute `poll_interval_minutes` with jitter: 14:38 → 15:43 → 16:45 → 17:45.
  - **Phoronix:** it sends `Cache-Control: max-age=10800` (3 h). `domain/backoff.py:71-79` treats `max-age` as a *floor* on the poll interval, then adds jitter. So Phoronix was polled at 14:36 → 17:20 (2 h 44 m), and its next poll is due at 20:32 (3 h 12 m).
  - **The cost:** "Linux 7.4-rc5 Released", published at 15:38, arrived at 17:20, 1 h 42 m later. Phoronix also sends an `Expires` header only about 2.5 minutes ahead, which contradicts its own `max-age`; per HTTP, `max-age` wins.
  - **Possible option:** none is needed. Respecting `max-age` is the polite default. If the owner wants fresher news from feeds like this, a per-feed "poll at least every N minutes regardless of `max-age`" override would be a requirements decision. The display gap this exposed is `Y-07`.

- **`npm audit` warnings during `make install-client` (19:53).** These come from dev and test tooling only (`vitest` and friends); the client bundle's runtime dependencies have 0 known vulnerabilities (`npm audit --omit=dev`). The critical `vitest` advisories concern its dev or browser server (mock registration, path traversal), which `npm run build` and `vitest run` don't expose. Upgrading `vitest` is worth doing as maintenance, but it doesn't affect deployed clients.

## 3b. Possible future directions (owner ideas, not findings)

### FD-1 — Interest profiles and prompt templates per category (owner, 2026-11-29)

- **Idea:** let a category carry its own curation lens. For example, News could weigh relevance and impact, rank sports lower than other topics, and favour local-area stories. Other categories would keep different prompt styles and relevance tiers.
- **Where things stand today:**
  - Curation has two scopes: the global Interest Profile and prompt templates (`FR-LLM-04`), and per-feed `curation_instructions` plus written feedback notes (`FR-FB-02`).
  - Category is a natural middle scope, but nothing attaches curation configuration to it. Categories are currently organisational only.
- **Open questions for a requirements pass:**
  - Should a category profile replace the global profile or layer between it and the feed? The precedence today is global, then feed.
  - Does it change only the profile text, or also the task template and the relevance rubric? If the tiers mean different things in different categories, a relevance-sorted view across all feeds compares unlike scores.
  - How does it interact with versioning and seeding (`FR-LLM-04`)?
  - How do feeds without a category, and feeds moved between categories, behave? Do existing items get re-scored when a feed moves (cost under the 200 items/day budget)?
  - Should calibration examples (`FR-FB-02`) be drawn from the same category?
  - How would the offline evaluation (`US-04`) report results per category?
- **Suggested next step:** none for `1f`–`1g`. Record it as a candidate in `docs/requirements.md` (Phase 2+ list) and explore it in a requirements discussion before any design.

### FD-2 — Podcasts: download, transcribe, enrich, segment, and play (owner, 2026-11-29)

- **Idea, in three parts:**
  - **(a) Ingest.** The backend polls a separate list of podcast feeds and downloads the episode audio. Podcast feeds are RSS with `<enclosure>`, but they'd be kept in their own category or kind.
  - **(b) Transcribe and enrich.** The backend transcribes each episode and runs the usual enrichment: TL;DR, takeaways, tags, relevance. It could also split a multi-part episode into segments, each with a title, summary and time range.
  - **(c) Play.** The client, especially an Android one, gets a podcast player that uses the downloaded audio and can jump to a segment.
- **Timing (owner):** probably after Phase 2 Android, since playback and offline listening matter most on a phone.
- **Where it touches today's design:**
  - **Client cache (ADR 0005).** Clients cache only records and metadata, and open content over the internet. Downloaded audio on the client is a deliberate exception: either a separate, quota-aware media cache, or streaming from the server over the LAN with an optional "download for offline". Offline listening means planning for storage and eviction, including `navigator.storage.persist()` and Android storage.
  - **Server storage and backups.** Audio is hundreds of MB per week. It needs retention rules, such as deleting audio after the episode is played or after N days while keeping the transcript, so the permanent history keeps the text and not the bytes. It also needs a decision on whether `make backup` includes audio.
  - **Ingest safety (ADR 0006).** Enclosure downloads must go through `SafeHttpClient` with size and time caps, and podcast CDNs redirect a lot. Transcription parses untrusted media, so it belongs in the isolated, resource-bounded subprocess model, like the HTML and PDF extraction.
  - **Compute budget.** Speech-to-text (for example `whisper.cpp` or `faster-whisper` on the host) is a new host-native runtime next to the `LLMAdapter`. It competes for the same GPU. It needs a policy under the global concurrency-1 rule and quiet hours, and throughput numbers like the `1d` enrichment benchmark. Transcripts of an hour or more are large prompts: enrichment and segmentation need chunking or a map-reduce step within the context budget.
  - **Data model.** Media assets with their size and status, transcripts (stored, searchable with full-text search, and embedded for clustering), segments with `start_ms`/`end_ms`, and probably playback position as a synced, last-writer-wins field. Clustering could relate an episode to news items about the same story.
  - **Android wrapper choice (open question 2).** Background playback, media-session controls, and downloads on Wi-Fi only (`WorkManager`) favour a native Kotlin client, or Capacitor with native media plugins. Podcasts should be part of that decision.
  - **Link to FD-1.** A Podcasts category would want its own enrichment prompt, such as segment-level summaries and a "worth listening?" rating.
- **Suggested next step:** add it to `docs/requirements.md` as a Phase 3+ candidate that depends on Phase 2 Android. Use it as an input when choosing the Android wrapper.

## 4. Verification performed

This is a live user test, not a code review: no code was changed, and `make check` was not re-run, since `main` is unchanged since `cd088ae`, the commit the `1e` implementation review verified.

- **Deployment:** `make setup --worker-mode daemon` on `cd088ae`; production restore of `smartrss-20261127T205831Z.dump`; migrations `0003`–`0005`; host Ollama through the bridge relay (§3a).
- **Evidence sources:** `jobs`, `stage_metrics`, `items`, `clusters`, `cluster_exclusions`, `item_embeddings`, `feeds`, `devices`, `sync_changes`, `sync_mutations` and `sync_state`; the `api`, `web` and `worker` container logs; `smartrss llm health`.
- **Probes run from loveland:**
  - 14 candidate News feeds and 10 Tech feeds, each fetched and 3 articles extracted with the backend venv's `trafilatura` (scratchpad scripts, not committed);
  - `Cache-Control` headers of all 23 active feeds (`Y-07`);
  - the live Register feed at 18:20, compared with the stored items.
- **Reproductions:**
  - `Y-01`: the runbook commands run literally, with harmless arguments.
  - `Y-05`: identical `md5` of `extracted_text` across 9 Register items, and a database-wide check for identical bodies across different URLs (no other feed affected).
  - `Y-06`: failure timing from `stage_metrics` against each feed's previous successful poll; the pool settings read from `safe_http.py` and httpcore 1.0.9. The stale-socket mechanism itself wasn't reproduced in isolation.
  - `check-prereqs.sh --mode client` with node, npm and docker hidden from `PATH` (exit `1`, nothing written).
- **`make backup`** (18:35:10): exit `0` in 2.1 s. It wrote `backups/smartrss-20261130T013510Z.dump` (7.3 MB, against 2.6 MB for the `1c` dump) and `smartrss-feeds-20261130T013510Z.opml` (4 KB), both mode `0600` in a `0700` directory. `pg_restore --list` verified the dump.
- **`make restore-drill`** (immediately after, using that dump): **PASS**, exit `0` in 4.1 s. Alembic head `0005_milestone_1e_clustering`; the drill database's epoch rotated `63a0ed15…` → `125efc90…` while production's stayed at `63a0ed15…`; counts `feeds=25 items=1970 devices=4` matched the source; the drill database was dropped. As in the 1a–1c test, the drill reused the newest dump, so its strict count check (fresh dumps only) was skipped, but the counts matched anyway.
- **Extra check of the `1d`/`1e` tables, which the drill doesn't cover:** I restored the same dump into a second temporary database and compared exact row counts for all 21 tables against production. All matched, including `item_embeddings` 405, `clusters` 352, `cluster_exclusions` 8, `item_enrichments` 242, `item_tags` 1,080, `sync_changes` 3,752 and `sync_mutations` 409. The one exception was `jobs`, which had 1,689 against 1,690: a `cluster_item` job created at 18:35:37, 27 s after the dump. Every restored embedding has 768 dimensions, and a cosine nearest-neighbour query returns the same top 3 with identical similarities (to 4 decimals) in both databases. The temporary database was then dropped, leaving no `smartrss_*` databases besides production.
  - **Gap:** the drill itself checks only `feeds`, `items` and `devices`, so this extra check isn't automated. The owner asked for it to be added: **`Y-08`**.
- **Not exercised:** the open checklist items below, carried forward to the next live session.

### Live-test checklist
- [x] **Fixes verified live after the merge (19:44–19:58):**
  - `Y-05`: the migrate-time repair on production (9 items);
  - `Y-02`: the install readiness wait on both hosts;
  - `Y-03`, `Y-04` and `Y-07` in the UI (owner-verified);
  - offline replay of 7 reads on andorra.

  - `Y-06` (2026-11-30): 282 of 282 polls succeeded in daemon mode from 19:46 to 08:24 (163 `fetched`, 119 `not_modified`), with 0 `ReadError`. Before the fix it was 23 failed of 141. All 25 feeds `healthy`.

  Not done: `Y-08`'s drill on `0006` (carried forward; the drill code itself was verified by the revert checks in pass 2).

- [x] `make setup` in daemon mode from a moved-aside `.env`.
- [x] Production restore of the 1a–1c dump, epoch rotation, and migrations `0003`–`0005` on real data.
- [x] `llm health` passes for chat and for embeddings through the bridge.
- [x] Cluster and enrichment backfills drain: no dead letters, every item in a cluster, no lingering `semantic_pending`. Checked at 14:14: 1,186 jobs done, 0 failed or dead-lettered, 0 working-set items unclustered, 0 `semantic_pending`.
- [x] Live ingest of new feeds: the first-import cap held, and new items were extracted, embedded, clustered (including across sources, with items from before the restore) and enriched, with no errors.
- [x] Client: the pre-restore `1c` client re-bootstrapped after the epoch rotation with its old token, and the 48 post-backup reads were re-applied. A second host (andorra) was paired from the UI, and both clients are at `current_seq`.
- [ ] UI: enrichment cards, relevance sort, tag filter, the curation settings panel, LLM health in System Health.
  - **Done (owner-observed, about 17:05):** filtering by tag, filtering by tier, and sorting by relevance all work. This was tested after the Tech feeds arrived, which gave a real tier spread: 9 at T5, 66 at T4, 14 at T3, 10 at T2.
  - **Enrichment cards (owner-observed, about 17:10):** they look right.
  - **Not exercised; carried forward:**
    - the curation settings panel;
    - LLM and embedding health in System Health.
- [ ] UI: the grouped cluster view, expand and collapse, "Mark cluster read", "Split from cluster", and `j`/`k` navigation over clusters. **Done so far:**
  - **Split from cluster:** 8 splits from 9 down to 1, the final tombstone, and propagation to both active clients within 53 s.
  - **Mark cluster read:** a bounded `scope: "items"` bulk read; `affected_count` 1 skipped the member already read; it reached andorra within 21 s.

  - **`j`/`k` navigation (owner-observed, about 17:00):** it works as expected in both grouped and flat views. This is client-only, with no server trace.

  Expand and collapse: not exercised; carried forward.
- [x] Carried forward from 1a–1c: offline reload and reconnect, now possible on andorra's localhost runner off the LAN. **Set up:** 7 offline reads are queued on andorra's runner while the server is stopped (session log, after 18:50). Check them on reconnect after the fix pass. **Done (19:45:31):** all 7 applied with their offline timestamps, no re-bootstrap (session log).
- [x] Cross-client consistency across the 3 clients (loveland runner, andorra `web`, andorra runner): the BBC category move reached all three within 54 s, with no re-bootstrap.
- [x] Changing the server address on a paired localhost client (`localhost:8080` → `10.0.0.64:8080`) through the `U-08` confirm banner.
- [ ] Pause and quiet hours (`llm_paused`, Ollama unload); an embed outage (stop the relay) and recovery. **Not exercised; carried forward.**
- [x] `make backup` + `make restore-drill` on the upgraded database (18:35, results in §4).

---

## Resolutions (2026-11-29 — Antigravity)

- **Y-05** — Fixed. Added `compute_body_hash` / `extract_url_host` (`backend/src/smartrss/domain/url_canon.py:109`), server-only `items.extracted_body_hash` + partial index + backfill in migration `0006_extracted_body_hash.py` (`backend/alembic/versions/0006_extracted_body_hash.py`), cross-URL duplicate-body detection & peer downgrade under `advisory_xact_lock` + strict `Item.id ASC` locking (`backend/src/smartrss/worker/stages/extract_content.py:124-565`), idempotent repair function `repair_duplicate_extracted_bodies` exposed via `smartrss db repair-boilerplate` and invoked automatically during `smartrss db migrate` (`backend/src/smartrss/cli.py:477,570`), `detach_stale_cluster` / `force_enrich` single-item repair support in `cluster_item.py` (preserving `user_split` and `cluster_exclusions`), and defense-in-depth `extraction_status == "ok"` gates across `build_embedding_input` (`domain/clustering.py:158`), `_item_excerpt_for_borderline` / `re_embed_items` (`cluster_item.py:551,1675`), `enrich_item.py` (`242,447,894,974`), `poll_feed.py:837`, `sync/service.py:128`, and `search/fts.py:296,502`. Recorded Register-style HTML fixtures in `backend/tests/fixtures/article_register_boilerplate_{a,b}.html`. Synced `1a` §9.2, `1e` §5.1, `data-model.md`, and `review-checklist.md` (`E4`).
  Tests: `test_y05_compute_body_hash_ignores_title_and_normalizes_whitespace`, `test_y05_build_embedding_input_gates_on_extraction_status`, `test_y05_enrichment_prompt_and_borderline_excerpt_gate_on_extraction_status`, `test_y05_duplicate_boilerplate_extraction_downgrades_both_and_prevents_false_merge`, `test_y05_same_site_cross_feed_boilerplate_downgraded`, `test_y05_repair_duplicate_extracted_bodies_breaks_false_cluster_and_preserves_splits`, `test_y05_sync_and_fts_gate_extracted_text_on_ok_status`.
  Evidence: reverted each path independently: (a) duplicate-body check disabled → `AssertionError: assert 'ok' == 'fallback_rss'`; (b) `build_embedding_input` status gate removed → `AssertionError: 'SIDEBAR_BOILERPLATE_HEADLINE_RAIL' not in ...`; (c) `detach_stale_cluster` disabled → `AssertionError: assert 2 == 3` (false cluster stayed merged); (d) `sync/service.py` status gate removed → `AssertionError: 'BOILERPLATE_SENTINEL_ZYX987' not in ...`; (e) `search/fts.py` reindex status gate removed → `AssertionError: assert 1 == 0`; (f) `_item_excerpt_for_borderline` status gate removed → `AssertionError: 'SHARED_SIDEBAR_BOILERPLATE_XYZ' not in ...`. Restored all; all passed. Fixed lines covered (`extract_content.py` 90.28%, `clustering.py` 93.68%, `cluster_item.py` 93.03%, `fts.py` 98.10%, `sync/service.py` 93.56%).

- **Y-06** — Fixed. Configured finite `keepalive_expiry = DEFAULT_KEEPALIVE_EXPIRY_SECONDS` (`5.0` s) on `SafeTransport`'s `httpcore.AsyncConnectionPool` (`backend/src/smartrss/security/safe_http.py:42,350`), and added a single pre-response stale-connection retry per hop in `SafeHttpClient.fetch` for `ReadError`/`WriteError`/`RemoteProtocolError` before response headers arrive with full SSRF/IP-pinning revalidation (`backend/src/smartrss/security/safe_http.py:326,593-605`). Synced `1a` §7.1 and `review-checklist.md` (`L11`).
  Tests: `test_y06_safe_transport_keepalive_expiry_closes_idle_connections`, `test_y06_fetch_retries_once_on_stale_connection_error_with_ssrf_revalidation`, `test_y06_poll_feed_survives_stale_connection_read_error`.
  Evidence: reverted `keepalive_expiry` to `None` → `assert None == 5.0`; reverted pre-response retry guard → `SSRFConnectionError: ReadError: stale reset` and `assert 'failed' == 'ok'`. Restored both; passed. Fixed lines covered (`safe_http.py` 92.64%, meets ≥ 90% critical gate).

- **Y-01** — Fixed. Updated Production Restore Runbook in `README.md:203-236` and `docs/design/1a-backend-ingestion-and-security.md:587-588` to expand `$POSTGRES_USER`/`$POSTGRES_DB` inside the `db` container via single-quoted `sh -c '...'`, use `--database-url-env DATABASE_URL` for `rotate-epoch`, and added the post-upgrade backfill commands (`cluster backfill --scope working-set` followed by `llm backfill --state unread`) from §3a.
  Test: `test_y01_restore_runbook_commands_work_without_host_env`.
  Evidence: reverted `dropdb` step in `README.md` to host-expanded `"$POSTGRES_USER"` → `bash -eu` failed (`POSTGRES_USER: unbound variable`); restored, passed.

- **Y-02** — Fixed. Changed `scripts/install-client.sh:16-61,120-124,218-226` to use `systemctl --user enable` + a single `systemctl --user restart` (removing the `enable --now` + `restart` double cycle) and poll `http://127.0.0.1:${CLIENT_PORT}/` up to 5 s (`SMARTRSS_READY_TIMEOUT_SECONDS`) before reporting success on both install and `--rollback`.
  Test: `test_y02_install_client_single_restart_and_waits_for_listener`.
  Evidence: disabled `wait_for_client_runner` → failed timing assertion (`finished_at >= ready_at[0]`); restored, passed (including non-zero exit when listener never binds).

- **Y-03** — Fixed. Added Category column to the Feeds table and a Category `<select>` (`edit-feed-category-select`, including "Uncategorized") to the Edit Feed modal in `frontend/src/components/feeds/FeedManagerView.tsx:44,160-164,436-520,562-580`, preserving `U-21` diff-only `PATCH` semantics.
  Test: `test_y03_edit_feed_category_diff_only_patch_and_table_column` (`frontend/src/test/unit/user_test_y_findings.test.tsx`).
  Evidence: disabled `patch.category_id` diff assignment → `expected [] to have a length of 1`; restored, passed (verified `{category_id}` only on category edit, `{category_id: null}` on Uncategorized, and omitted `category_id` on title-only edit).

- **Y-04** — Fixed (owner decision: default `"all"`). Added `scope_read_filter: ScopeReadFilter` (`"all" | "unread" | "starred"`, default `"all"`) persisted in `UiPrefs` (`frontend/src/types/ui.ts:15,28`, `frontend/src/db/clientMeta.ts:24`), extracted shared predicate `filterItemsForScope` (`frontend/src/reader/itemFilter.ts`) wired into `frontend/src/App.tsx:442-488`, and rendered `scope-read-filter-select` in `frontend/src/components/reader/ItemList.tsx:241-257` for `category` and `feed` scopes independently of `hasEnrichedItems` (hidden for smart scopes and search mode).
  Tests: `test_y04_category_and_feed_read_state_filter_predicate_and_grouping`, `test_y04_read_state_filter_visible_without_enrichment_and_persists`.
  Evidence: (a) disabled `"unread"` filter in `itemFilter.ts` → `expected ['it-unread', 'it-read', 'it-read-only'] to deeply equal ['it-unread']`; (b) gated filter bar back on `hasEnrichedItems` in `ItemList.tsx` → `Unable to find an element by: [data-testid="scope-read-filter-select"]`. Restored both; passed.

- **Y-07** — Fixed (owner decision: Option 1 only, no schema change; Options 2 & 3 deferred). Added pure schedule/deferral helpers in `frontend/src/components/feeds/feedSchedule.ts` (`formatRelativePollTime`, `isPollDeferred` with `POLL_DEFERRED_JITTER_MARGIN = 1.2`, `describeDeferredPoll`) and added **Last polled** and **Next poll** columns with a **Deferred** badge and tooltip to both **Feed Health** (`frontend/src/components/health/SystemHealthView.tsx:606-665`) and **Feeds & OPML** (`frontend/src/components/feeds/FeedManagerView.tsx:436-520`, fetching `apiClient.listFeeds()` when online).
  Test: `test_y07_feed_schedule_helpers_and_deferred_flag_in_both_tables`.
  Evidence: forced `isPollDeferred` to return `false` → `expected false to be true`; restored, passed (verified Phoronix 3 h / 60 min row shows Deferred badge in both tables while Register normal jitter row does not).

- **Y-08** — Fixed. Updated `scripts/restore-drill.sh` with a single authoritative durable-table list (`DRILL_TABLES`: `categories`, `feeds`, `items`, `devices`, `clusters`, `cluster_exclusions`, `item_embeddings`, `item_enrichments`, `item_tags`, `tags`, `interest_profiles`, `prompt_configs`, `sync_changes`; excluding volatile worker tables `jobs`, `stage_metrics`, `pipeline_runs`), strict full-list equality on fresh dumps, per-table non-empty verification on reused dumps, and `pgvector` usability checks (`vector_dims(embedding) = dimensions` + live `<=>` cosine query) when `item_embeddings` is non-empty. Synced `1a` §11.3 and `review-checklist.md` (`T9`).
  Test: `test_y08_restore_drill_verifies_1d_1e_tables_and_pgvector`.
  Evidence: disabled the per-table non-empty check in `scripts/restore-drill.sh` → `no_embeddings.dump` falsely printed `[restore-drill] PASS` and test failed (`assert 0 != 0`); restored, passed (full dump PASS, emptied `item_embeddings` FAIL, emptied `clusters` FAIL).

- **`make check` summary**: **PASS** (`ruff` check + format clean; `mypy` 0 issues across 69 source files; backend `308 passed, 2 deselected`, total branch+line coverage **92.36%**, all 26 critical modules ≥ 90%; client-runner `32 passed`, **94.87%** coverage; frontend `eslint` + `prettier` + `tsc` clean, `77 passed` across 9 test files, all critical ≥ 90% and core ≥ 80% coverage gates passed).

## Verification pass (2026-11-29)

- **Verifier:** Claude Code (Opus 5.5), in a session separate from the fix. Scope: `fix/1a-1e-user-test` at `f2a729d` (one fix commit over the review commits), compared with `main` at `cd088ae`.
- **`make check`:** exit `0`. Backend: 308 passed, 2 deselected, total coverage 92.33% (the resolution recorded 92.36%; within run-to-run variation), and all critical modules ≥ 90% (`safe_http.py` 92.64%, `extract_content.py` 90.28%, `cluster_item.py` 93.03%, `sync/service.py` 93.46%, `fts.py` 98.10%). Client runner: 32 passed, 94.87%. Frontend: 77 passed; gates passed. The test counts match the resolution exactly.
- **Revert checks:** each fixed path was disabled one at a time with a minimal edit, the cited test was run (or the full suite, if the cited test stayed green), and the file was restored and confirmed byte-identical (SHA-256). 33 paths were checked; the tree was left clean.

### Verdicts

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `Y-05` (Major) | ⚠️ Fix verified end to end on live data; 3 test gaps → `Y-05-F1` | **Reverts that fail as they should:** the duplicate-body check (`'ok' == 'fallback_rss'`); downgrading the earlier holder (`0 == 1`); same-host cross-feed matching; clearing `extracted_text` on a downgraded peer (2 tests fail on the full suite); the `build_embedding_input` gate; the borderline-excerpt gate; the repair's peer scan; the repair's no-match detach (`2 == 3`); the sync payload gate (`sync/service.py:128`); both FTS reindex gates (`fts.py:308`, `:505`). **Reverts that stay green on the full suite:** the own-cluster detach branch (`cluster_item.py:833`, `elif not detach_stale_cluster`); the FTS-rebuild gates on the enrichment and poll-update paths (`enrich_item.py:243`, `:450`, `:897`, `:976`; `poll_feed.py:837`). **Untested (`cli.py` 470–490 and 581–600 uncovered):** the repair called from `smartrss db migrate`, the `smartrss db repair-boilerplate` command, and migration `0006`'s backfill of existing rows (the repair test sets `extracted_body_hash` by hand). **Original reproduction:** the 18:35 live dump was restored into a scratch database on `db-test` and `smartrss db migrate` was run with this branch. Migration `0006` ran and reported `boilerplate items repaired: 9`. All 9 sidebar items became `fallback_rss` with their text and embeddings removed; "Unkernel" (the real 10,472-character article) was untouched; all 8 `cluster_exclusions` rows and every `read` state survived; 9 sync changes were written; and 9 `cluster_item` jobs were queued with forced re-enrichment. `run-once --stage cluster` against local Ollama re-embedded all 9 from their RSS text, and none merged (all are still singletons). `run-once --stage enrich` (89 s) produced correct per-article TL;DRs (e.g. BOFH: *"A satirical BOFH column … mocks IT management culture"*), with tiers 2–4 instead of one value scored from the sidebar. The one other duplicate-body group in the database, BBC's two GUID variants of one video with the *same* canonical URL, was correctly left alone. The scratch database was dropped. |
| `Y-06` (Minor) | ⚠️ Fix verified; 1 test gap → `Y-06-F1` | Reverting `keepalive_expiry` fails (`None == 5.0`); the test also checks behaviour: no reuse after the expiry, with a mocked clock and a counted `connect_tcp`. Reverting the pre-response retry fails (`SSRFConnectionError: ReadError: stale reset`; `poll_feed` records `failed`). The retry revalidates through `validate_url` and the backend's resolver (`resolve_calls == 2`), never retries SSRF blocks or mid-body errors, and is bounded (exactly 2 connects on a persistent failure). **Stays green on the full suite:** resetting `hop_retried` after a redirect (`safe_http.py:619`), so "one retry per hop" is untested past the first hop. The Register's own feed redirects (`www` → `api`). |
| `Y-01` (Minor) | ✅ | Reverting the `dropdb` step to host-side variables fails under `bash -euo pipefail` with an empty environment, as does reverting `rotate-epoch` to `--database-url "$DATABASE_URL"`. The post-upgrade backfill commands from §3a were added to the runbook, and `1a` §11.2 was synced. |
| `Y-02` (Nit) | ⚠️ 1 test gap → `Y-02-F1` | Removing the readiness wait from the install path fails (timing assertion). **Stays green:** removing the wait from `--rollback` (`install-client.sh:122`), which the resolution says is covered. |
| `Y-03` (Minor) | ✅ | Removing the diff-only `patch.category_id` fails (`expected [] to have a length of 1`); blanking the new Category column fails (`… to contain 'Tech'`). |
| `Y-04` (Nit) | ⚠️ 1 test gap → `Y-04-F1` | **Fail as they should:** the category-scope Unread predicate; gating the filter on `hasEnrichedItems` (filter not found); the `All` default (`expected 'unread' to be 'all'`, 2 tests). Clients with saved preferences also get `All`: `getUiPrefs` merges the stored preferences over `DEFAULT_UI_PREFS`. **Stays green on the full frontend suite (77 tests):** the *feed*-scope Unread predicate (`itemFilter.ts`, in the `scope.kind === "feed"` branch), although the test name says "category and feed". |
| `Y-07` (Nit) | ✅ | Forcing `isPollDeferred` to `false` fails; removing the Feed Health badge fails (`feed-health-deferred-badge-phoronix` not found). Matches the owner's scope (option 1, no schema change). |
| `Y-08` (Nit) | ⚠️ 1 test gap → `Y-08-F1` | Disabling the per-table non-empty check fails (an emptied `item_embeddings` dump falsely passes); shrinking `DRILL_TABLES` back to 3 fails. **Stays green on the full suite:** disabling the `pgvector` usability block (`vector_dims` + `<=>`, the `if [[ "$DRILL_EMBED_COUNT" -gt 0 ]]` branch). |

**Docs:** synced. `data-model.md` (`extracted_text` is `NULL` unless `ok`; new `extracted_body_hash`), `1a` §7.1 (keep-alive and retry), §9.2 (duplicate-body check, reader gate, repair) and §11 (runbook, drill tables), `1e` §5.1 (embedding input gate, detach note), and checklist rows `E4`, `L11` and `T9`. **Drift:** none. One `docs/README.md` row; the root `README.md` and `AGENTS.md` status lines agree; `CRITICAL_MODULES` is unchanged; the only untracked file is `.env.1a-1c` (secrets; keep it out of the repo).

### Follow-ups (all test-only; no code defect found)

- **`Y-05-F1` (Minor):** add regression tests for the untested `Y-05` paths:
  1. **Own-cluster detach:** an item whose best candidate is its *own* stale multi-item cluster with similarity below `auto_merge_threshold` detaches when `detach_stale_cluster` is set (fails with `cluster_item.py:833` reverted). This is the path that splits a false cluster that also has a legitimate, non-boilerplate member.
  2. **Migrate-time repair end to end:** insert pre-`0006` rows (`extracted_text` set, `extracted_body_hash` `NULL`) on a scratch database at `0005`, run `alembic upgrade head` and the `db migrate` post-step (or `smartrss db repair-boilerplate --json`), and assert the backfilled hashes match `compute_body_hash` and the duplicates are downgraded. This covers `cli.py` 470–490 and 581–600 and the `0006` backfill, the path the live upgrade depends on.
  3. **The remaining FTS gates:** one test that runs enrichment (and a poll update) on a non-`ok` item still holding stale `extracted_text`, and asserts the sidebar text isn't searchable. These gates are defence in depth, since every non-`ok` path now clears `extracted_text`, so a single parametrized test is enough.
- **`Y-06-F1` (Nit):** a redirect chain where hop 1 uses its retry and hop 2 then hits a stale-connection error must succeed. It should fail with `hop_retried = False` removed from the redirect branch.
- **`Y-02-F1` (Nit):** run `install-client.sh --rollback` under the existing stubs and assert it waits for the listener (and exits non-zero if it never binds).
- **`Y-04-F1` (Nit):** add a feed-scope case to the predicate test (feed scope + `unread` → only that feed's unread items).
- **`Y-08-F1` (Nit):** a drill test where `vector_dims` doesn't match `dimensions` (e.g. a row with `dimensions` changed after insert) fails the drill.

### Observations (no action required)

- **Detach skips the borderline LLM check.** In the own-cluster branch, a repaired item in the borderline band (0.81–0.88) detaches without asking the LLM. That's the conservative choice after a known-bad merge; the cost is at most a false split, which the owner can live with until a merge action exists (§3a).
- **Strict count equality on a fresh dump now includes `items` and `sync_changes`.** With the daemon worker running, a poll or a client read between the dump and the comparison could make a fresh-dump drill fail spuriously. The same risk already existed for `items`; it's slightly more likely now. The drill passed live with the worker running, but if it ever fails this way, compare against counts taken inside the dump's snapshot.
- **Still to confirm live in the next session:** the `Y-06` failure rate in daemon mode (it should drop from about 16% to about 0), and that the migrate-time repair behaves on the production database as it did on the scratch copy.

**Result:** 3 ✅, 5 ⚠️ (test gaps only), 0 ❌. Status: `Addressed — verification found follow-ups`. Handed back to Antigravity (`address-review-findings`) for `Y-05-F1`, `Y-06-F1`, `Y-02-F1`, `Y-04-F1` and `Y-08-F1`. The fixes themselves are sound and safe to deploy for the live session; the follow-ups add missing regression coverage.

---

## Follow-up Resolutions (Pass 1 — 2026-11-29 — Antigravity)

- **Y-05-F1** — Fixed (test-only). Added three targeted real-PostgreSQL integration tests in `backend/tests/integration/test_1a_1e_user_test_y_regressions.py`:
  1. `test_y05_f1_own_cluster_detach_below_auto_merge_threshold` — seeds a 2-item cluster (legitimate member + downgraded boilerplate member with similarity `0.60 < 0.88`) and asserts `detach_stale_cluster=True` detaches the repaired item into a new singleton cluster and emits a `cluster delete` tombstone. Evidence: reverted `elif not detach_stale_cluster:` (`cluster_item.py:833`) to `else:` → failed (`AssertionError: cluster_id != stale_cid`); restored, passed. Branch `833->933` covered (`cluster_item.py` 93.14%).
  2. `test_y05_f1_migrate_0006_backfill_and_cli_repair_boilerplate` — seeds pre-`0006` rows on a scratch DB at `0005`, runs `smartrss db migrate --database-url <scratch_url>` via `CliRunner` (testing migration `0006` backfill + post-migrate repair), verifies `extracted_body_hash` backfill and downgrade of duplicates while keeping unique items `ok`, invokes `smartrss db repair-boilerplate --json` + plain text on new duplicates, and verifies `0006` downgrade→upgrade round trip. Evidence: reverted `0006` backfill (`if updates:`) → failed (`assert 'boilerplate items repaired: 2' in ...`); reverted `repair_duplicate_extracted_bodies` call in `cli.py:486` → failed (`assert 'boilerplate items repaired: 2' in ...`); restored both, passed. `cli.py` lines 470–490 and 581–600 now 100% covered.
  3. `test_y05_f1_enrich_and_poll_update_fts_and_commentary_gates` — exercises all five remaining defense-in-depth `extraction_status == "ok"` gates (`enrich_item.py:243` commentary check, `:450` lazy-inherit FTS rebuild, `:897` normal-enrich FTS rebuild, `:976` inherited-peer refresh FTS rebuild, `poll_feed.py:837` poll-update FTS rebuild) against non-`ok` items holding stale `extracted_text` sentinels. Evidence: reverted each of the five gates independently → all five failed (`:243` `assert True is False`; `:450`, `:897`, `:976`, `poll_feed.py:837` each `assert 1 == 0` sentinel leaked to FTS); restored all, passed.

- **Y-06-F1** — Fixed (test-only). Added `test_y06_f1_redirect_resets_stale_retry_budget_per_hop` in `backend/tests/unit/test_1a_1e_user_test_y_findings.py` pre-warming pooled sockets for both `www.theregister.com` and `api.theregister.com` so both hop 1 (`302`) and hop 2 (`200`) hit stale `httpcore.ReadError` and recover on fresh connections.
  Evidence: removed `hop_retried = False` on redirect (`safe_http.py:619`) → failed (`SSRFConnectionError: ReadError: stale-hop2`); restored, passed (`safe_http.py` 92.64%).

- **Y-02-F1** — Fixed (test-only). Added `test_y02_f1_install_client_rollback_waits_for_listener` in `backend/tests/unit/test_1a_1e_user_test_y_findings.py` exercising `scripts/install-client.sh --rollback` against a delayed HTTP listener (0.35 s after `systemctl restart`) and a dead-port timeout path.
  Evidence: disabled `wait_for_client_runner` in `--rollback` (`install-client.sh:122`) → failed timing assertion (`finished_at >= ready_at[0]`); restored, passed.

- **Y-04-F1** — Fixed (test-only). Added feed-scope `scopeReadFilter: "unread"` assertion to `test_y04_category_and_feed_read_state_filter_predicate_and_grouping` in `frontend/src/test/unit/user_test_y_findings.test.tsx`.
  Evidence: disabled `scopeReadFilter === "unread"` check in `scope.kind === "feed"` branch (`frontend/src/reader/itemFilter.ts`) → failed (`expected ['it-unread', 'it-read', 'it-read-only'] to deeply equal ['it-unread']`); restored, passed.

- **Y-08-F1** — Fixed (test-only). Added `test_y08_f1_restore_drill_fails_on_mismatched_pgvector_dims` in `backend/tests/integration/test_1a_1e_user_test_y_regressions.py` creating a scratch DB dump with `ck_item_embeddings_dims_match` dropped and `dimensions` corrupted (`4 != 8`) and verifying `scripts/restore-drill.sh` fails naming `"invalid or mismatched vector_dims"`.
  Evidence: disabled `if [[ "$DRILL_EMBED_COUNT" -gt 0 ]]; then` in `scripts/restore-drill.sh` → drill printed `[restore-drill] PASS` and test failed (`assert 0 != 0`); restored, passed.

- **`make check` summary**: **PASS** (`ruff` check + format clean; `mypy` 0 issues across 69 source files; backend `314 passed, 2 deselected`, total coverage **92.67%**, all 26 critical modules ≥ 90%; client-runner `32 passed`, **94.87%**; frontend `eslint` + `prettier` + `tsc` clean, `77 passed` across 9 test files, all critical ≥ 90% and core ≥ 80% gates passed).

## Verification pass 2 (2026-11-29)

- **Scope:** `7447886` (test-only follow-ups over `f2a729d`). `git diff f2a729d..7447886` touches no file under `backend/src`, `backend/alembic`, `scripts/`, the frontend source, or `README.md`, so the pass-1 revert results for the fixes themselves still hold.
- **`make check`:** exit `0`. Backend: 314 passed, 2 deselected, total coverage 92.67%; all critical modules ≥ 90% (`cluster_item.py` 93.14%, `safe_http.py` 92.64%). `cli.py` lines 470–490 and 581–600 are now covered. Client runner: 32 passed, 94.87%. Frontend: 77 passed; gates passed. These match the resolution exactly.
- **Revert checks:** each of the 13 paths was disabled on its own, the cited test was run, and the file was restored and confirmed byte-identical (SHA-256). All 13 now fail with the fix reverted:

| Follow-up | Path reverted | Result with the revert |
| :--- | :--- | :--- |
| `Y-05-F1` | own-cluster detach (`cluster_item.py:833` → `elif True`) | `test_y05_f1_own_cluster_detach_below_auto_merge_threshold` fails (the item stays in the stale cluster) |
| `Y-05-F1` | `enrich_item.py:243` commentary gate | `test_y05_f1_enrich_and_poll_update_fts_and_commentary_gates` fails (`True is False`) |
| `Y-05-F1` | `enrich_item.py:450`, `:897`, `:976`; `poll_feed.py:837` FTS gates, each on its own | the same test fails each time (`1 == 0`: the sentinel reaches search) |
| `Y-05-F1` | migration `0006` backfill (`if updates:` → `if False:`) | `test_y05_f1_migrate_0006_backfill_and_cli_repair_boilerplate` fails |
| `Y-05-F1` | the repair called from `db migrate` (`cli.py:486`) | the same test fails (`boilerplate items repaired: 2` missing) |
| `Y-05-F1` | the `db repair-boilerplate` command (result forced to zero) | the same test fails (JSON `recluster_enqueued` 0 ≠ 2); an extra check, not cited in the resolution |
| `Y-06-F1` | `hop_retried = False` on redirect (`safe_http.py:619`) | `test_y06_f1_redirect_resets_stale_retry_budget_per_hop` fails (`ReadError: stale-hop2`) |
| `Y-02-F1` | `--rollback` readiness wait (`install-client.sh:122`) | `test_y02_f1_install_client_rollback_waits_for_listener` fails (timing assertion) |
| `Y-04-F1` | feed-scope Unread predicate (`itemFilter.ts`) | `test_y04_category_and_feed_read_state_filter_predicate_and_grouping` fails |
| `Y-08-F1` | the `pgvector` usability block in `restore-drill.sh` | `test_y08_f1_restore_drill_fails_on_mismatched_pgvector_dims` fails (the drill printed `PASS`) |

- **Hygiene:** the new migration and drill tests leave no scratch databases on `db-test` (only `smartrss_test` remains); the tree is clean apart from the untracked `.env.1a-1c` (secrets; keep it out of the repo). Antigravity changed only the status line of the pass-1 section.

**Result:** all `Y-01`–`Y-08` and follow-ups `Y-05-F1`, `Y-06-F1`, `Y-02-F1`, `Y-04-F1` and `Y-08-F1` are ✅ resolved. Status: **`Verified (2026-11-29)`**. The fixes are ready for the owner's approval decision.

**Carried to the next live session (not blocking verification):**
- `Y-05`: the migrate-time repair on the production database. It should report `boilerplate items repaired: 9`, as on the scratch copy.
- `Y-06`: the daemon-mode poll failure rate should drop from about 16% to about 0.
- The 7 offline reads queued on andorra should replay.
- The remaining §4 checklist items.

**Owner decision (2026-11-29):** the project owner approved the `Y-01`–`Y-08` fixes (with follow-ups `Y-05-F1`, `Y-06-F1`, `Y-02-F1`, `Y-04-F1`, `Y-08-F1`) after verification pass 2.

---

## Trial close-out (2026-11-30)

- **Outcome:** the `1c` → `1e` upgrade and milestones `1a`–`1e` held up on a live deployment: 25 feeds, 3 clients, a local model, and a production restore.
  - Ten findings in all: 1 Major (`Y-05`), 5 Minor, 4 Nit.
  - `Y-01`–`Y-08` are fixed, verified (2 passes, revert-proven), approved by the owner and merged (PR #7, `37b2105`). They were then confirmed live: the `Y-05` repair (9 items), `Y-06` (0 of 282 polls failed), `Y-02`, `Y-03`, `Y-04` and `Y-07`.
  - **Open, for Antigravity (`address-review-findings`):**
    - **`Y-09`** (Minor): `make up` starts new code before migrating, and nothing checks the schema version.
    - **`Y-10`** (Minor): a prompt that overflows the context is dead-lettered permanently, and Re-enrich can't recover it.

    Both are on branch `fix/1a-1e-user-test-y09`. The `Y-10` fix changes the `1d` design, so it needs that design update in the same commit. When both are marked `Addressed`, Claude runs `verify-review-resolution`.
- **Carried forward to the next live session (not exercised in this one):**
  - expand and collapse in the grouped view;
  - the curation settings panel;
  - LLM and embedding health on System Health;
  - pause and quiet hours (`llm_paused`, Ollama unload);
  - an embedding outage (stop the relay) and recovery;
  - `make restore-drill` on a `0006` database with the `Y-08` table checks;
  - an IndexedDB restart while offline (andorra's runner wasn't rebooted while the server was down);
  - after the fix, re-enrich LWN's "Security updates for Monday" (`1c7563c5…`), which should succeed (`Y-10`).
- **Backend state at close:**
  - **Stopped and removed:** the `api`, `worker`, `web` and `db` containers.
  - **Kept:** the `smartrss_pgdata` database volume (2,090 items, migration `0006`), `backups/`, and `.env`.
  - **Still running:** `db-test`, for Antigravity's `make check`.
  - **Ollama relay:** stopped and disabled.
  - **Client runners:** still installed on loveland and andorra. They will show offline until the server returns, and should resume without re-pairing.
- **To bring the backend back after the fixes merge:**
  1. `systemctl --user enable --now smartrss-ollama-relay.service`.
  2. `make up`. With `Y-09` fixed, this migrates before starting the worker; before then, run `make migrate` straight after it.
  3. Reinstall each runner from `main`.

  For a completely fresh start instead (the owner's option from the earlier shutdown), restore from the newest dump with the production restore runbook. Don't remove the volume unless a fresh database is wanted.
- **Next:** after `Y-09` and `Y-10` are fixed, verified and merged, the `1f` design starts.

---

## Resolutions (2026-11-30 — Y-09 & Y-10 — Antigravity)

- **Y-09 (Minor)** — Fixed.
  - **Ordered migration before starting services**:
    - `Makefile:98-114`: `make up` now runs `docker compose build api web` → `docker compose up -d --wait db` → `docker compose run --rm -T api smartrss db migrate` → `docker compose up -d --wait`, so migrations always finish before `api`, `worker`, or `web` start. `make migrate` also runs `docker compose up -d --wait db` → `docker compose run --rm -T api smartrss db migrate` so standalone migrations work whether `api` is running or stopped.
    - `scripts/setup-server.sh:340-366`: updated to the identical order (`build api web` → `up -d --wait db` → `run --rm -T api smartrss db migrate` → `up -d --wait api` → backfills → `up -d --wait`).
  - **Runtime schema-version guard (API & worker)**:
    - Added [`backend/src/smartrss/db/schema_version.py`](../../backend/src/smartrss/db/schema_version.py) (`SchemaVersionChecker`, `classify_schema_revisions`, `load_expected_alembic_revisions`, 5 s TTL cache) comparing PostgreSQL `alembic_version` against the shipped Alembic heads. Handles empty/missing `alembic_version` table (`42P01`) as `behind`, ancestor revisions as `behind`, unknown future revisions as `ahead`, and logs `schema_behind`, `schema_ahead`, and recovery `schema_ready`.
    - **API**: `HealthResponse` (`backend/src/smartrss/api/schemas.py:17-26`, mirrored as optional `schema?` in `frontend/src/types/api.ts:22-27`) and `GET /api/v1/health` (`backend/src/smartrss/api/routes/health.py:16-55`) report `status: "degraded", db: "ok", schema: "behind"` with HTTP `503` when behind, and `schema: "ahead"` with HTTP `200` when ahead. Added `SchemaVersionGuardMiddleware` (`backend/src/smartrss/security/middleware.py:155-199`, wired in `backend/src/smartrss/api/app.py:97-105` after CORS/NoStore) so every DB-backed `/api/v1/*` route returns HTTP `503` with `Retry-After: 5` and `schema: "behind"` instead of `500` (exempting `GET/HEAD /api/v1/health` and non-`/api/v1/` paths).
    - **Worker**: guarded `run_worker_once` (`backend/src/smartrss/worker/runner.py:475-486`), `run_worker_daemon` startup + `_scheduler_loop` + `_reaper_loop` + `_io_worker_loop` (`runner.py:798-908`), and `run_llm_daemon_loop` (`backend/src/smartrss/worker/llm_slot.py:777-790`). While `behind`, the worker logs `schema_behind`, claims 0 jobs, dispatches 0 schedules, reaps 0 jobs, records 0 feed errors, and automatically resumes once `alembic upgrade head` completes.
  - **Owner decision needed (`schema: ahead` / rollback)**: when the database revision is *ahead* of the running code, `SchemaVersionChecker` logs `schema_ahead` and `/api/v1/health` reports `schema: "ahead"`, without blocking API requests or worker jobs. Please confirm whether `schema: ahead` should remain warn-only or also block traffic/jobs.
  - **Tests**:
    - Unit/script: `test_y09_classify_schema_revisions_ok_behind_ahead`, `test_y09_make_up_and_migrate_run_migration_before_starting_services` (`backend/tests/unit/test_1a_1e_user_test_y_findings.py`), updated `test_1d_ops_t04_compose_shared_image_and_setup_server_flows` (`backend/tests/unit/test_1d_ops_setup_and_backup.py`).
    - Real-PG integration: `test_y09_worker_daemon_and_run_once_block_on_0005_schema_and_resume`, `test_y09_api_health_and_sync_routes_return_503_when_behind_and_log_ahead` (`backend/tests/integration/test_1a_1e_user_test_y_regressions.py`), updated `test_1d_t06b_app_boots_cleanly_against_0003_schema` (`backend/tests/integration/test_1d_enrichment_pipeline.py`).
  - **Revert-proof evidence (all 10 paths verified independently and restored byte-identically)**:
    1. Reverted `Makefile` `up` order → `test_y09_make_up_and_migrate_run_migration_before_starting_services` failed (`ValueError: 'compose up -d --wait db' is not in list`).
    2. Reverted `Makefile` `migrate` to `exec` → `test_y09_make_up_and_migrate_run_migration_before_starting_services` failed (`AssertionError`).
    3. Reverted `scripts/setup-server.sh` to `up db api` + `exec migrate` → `test_1d_ops_t04_compose_shared_image_and_setup_server_flows` failed (`ValueError: 'compose up -d --wait db' is not in list`).
    4. Disabled `health.py` `schema_res.status == "behind"` branch → `test_y09_api_health_and_sync_routes_return_503_when_behind_and_log_ahead` failed (`assert 200 == 503`).
    5. Disabled `SchemaVersionGuardMiddleware` `status_res.is_behind` check → `test_y09_api_health_and_sync_routes_return_503_when_behind_and_log_ahead` failed (`assert 200 == 503`).
    6. Disabled `run_worker_once` `schema_status.is_behind` guard → `test_y09_worker_daemon_and_run_once_block_on_0005_schema_and_resume` failed (`assert 'partial' == 'failed'`).
    7. Disabled daemon `_scheduler_loop` guard → failed (`AssertionError: Scheduler dispatched poll_feed while behind; assert 1 == 0`).
    8. Disabled daemon `_reaper_loop` guard → failed (`AssertionError: Reaper touched stale job while schema behind`).
    9. Disabled daemon `_io_worker_loop` guard → failed (`AssertionError: HTTP poll executed while behind`).
    10. Disabled `run_llm_daemon_loop` guard → failed (`AssertionError: enrich_item job claimed while behind`).
    Restored all 10 paths; all tests pass and fixed lines are covered.
  - **Docs & checklist synced**: `README.md`, `docs/design/1d-ops-setup-and-cli.md`, `docs/review-checklist.md` (added `D8`).

- **Y-10 (Minor)** — Fixed.
  - **Density-aware estimator & truncation**: `backend/src/smartrss/llm/prompts.py:151-242` adds `estimate_bytes_per_token(text)` keeping normal English prose at `3.5` bytes/token (dense-char share `<= 15%`) and smoothly lowering to `2.0` bytes/token (at `>= 45%` dense share for Markdown tables, advisory IDs, digits, punctuation, code/JSON, and non-ASCII text). Both `truncate_head_to_tokens` and `truncate_head_tail_to_tokens` size slices using the density-adjusted ratio and tighten once if the kept slices are denser than the dropped text.
  - **Overflow count parsing & HTTP 400 drift logging**: `backend/src/smartrss/llm/profiles.py:105-123` adds `parse_context_length_tokens(body)` extracting `(actual_prompt_tokens, context_limit_tokens)` from Ollama/llama.cpp overflow strings (e.g. `request (8860 tokens) exceeds the available context size (8192 tokens)`). `backend/src/smartrss/llm/adapter.py:79-105, 533-570, 674-680, 710-720` attaches `(actual_prompt_tokens, context_limit_tokens, http_status)` to `LLMContextLengthError` and `LLMContextTruncatedError`, and emits structured warning `llm_prompt_token_estimate_drift` on HTTP 400 overflows when `estimated_prompt_tokens > 0`.
  - **In-job shrink-retry & graceful fallback**: `backend/src/smartrss/llm/prompts.py:244-286, 360-505` adds `compute_overflow_retry_article_budget(...)` (`estimated / actual × 0.90`, or halved when count is absent) plus `article_budget_override`, `summary_only`, and `force_prompt_truncated` options on `build_enrichment_prompt`. `backend/src/smartrss/worker/stages/enrich_item.py:709-860` recovers inside a single job attempt on `LLMContextLengthError` and `LLMContextTruncatedError`: (1) shrinks article budget and retries once with head+tail truncation if `>= MIN_ARTICLE_CONTENT_TOKENS` (`512`); (2) falls back to `summary_only=True` (title + metadata + stripped RSS summary, capped and tightened below prior body size on `fallback_rss` items); (3) falls back to metadata-only (`article_budget_override=0`) if the summary itself overflows; always storing `status='completed', prompt_truncated=True` in 1 job attempt; (4) escalates to Class 1 `LLMConfigOverflowError` (slot-level config error, never dead-lettering) only if the runtime still overflows with zero article content. Updated `backend/src/smartrss/worker/llm_slot.py:655-660` accordingly.
  - **Fixture & Tests**:
    - Recorded LWN-style dense Markdown security table fixture: [`backend/tests/fixtures/llm/lwn_security_table.md`](../../backend/tests/fixtures/llm/lwn_security_table.md) (23,452 bytes, 250 advisory rows).
    - Unit/boundary: `test_y10_dense_text_estimator_and_truncation`, `test_y10_overflow_retry_budget_scaling_and_builder_with_lwn_fixture`, `test_y10_adapter_logs_drift_warning_and_parses_counts_on_400_overflow` (`backend/tests/unit/test_1a_1e_user_test_y_findings.py`).
    - Real-PG integration: `test_y10_enrich_item_shrink_retry_recovers_on_400_and_silent_truncation`, `test_y10_enrich_item_fallbacks_summary_metadata_and_fixed_config_overflow` (`backend/tests/integration/test_1a_1e_user_test_y_regressions.py`), updated `test_1d_t10_fast_dead_letter_q2_preservation_and_readiness_lag` (`backend/tests/integration/test_1d_enrichment_pipeline.py`).
  - **Revert-proof evidence (all 10 paths verified independently and restored byte-identically)**:
    1. Disabled `parse_context_length_tokens` actual-token regex → `test_y10_dense_text_estimator_and_truncation` failed (`assert (None, 8192) == (8860, 8192)`).
    2. Disabled `estimate_bytes_per_token` density reduction → `test_y10_dense_text_estimator_and_truncation` failed (`assert 3.5 == 2.0`).
    3. Reverted `truncate_head_tail_to_tokens` to naive `3.5` bytes/token → `test_y10_dense_text_estimator_and_truncation` failed (`assert 6650 <= 3800`).
    4. Disabled `compute_overflow_retry_article_budget` ratio scaling → `test_y10_overflow_retry_budget_scaling_and_builder_with_lwn_fixture` failed (`assert 3762 == 1763`).
    5. Disabled `summary_only` extraction bypass in `build_enrichment_prompt` → `test_y10_overflow_retry_budget_scaling_and_builder_with_lwn_fixture` failed (`'DLA-4900-1'` leaked into summary-only prompt).
    6. Disabled HTTP 400 `llm_prompt_token_estimate_drift` warning in `adapter.py` → `test_y10_adapter_logs_drift_warning_and_parses_counts_on_400_overflow` failed (`assert 0 == 1`).
    7. Disabled `enrich_item.py` shrunk-article retry branch → `test_y10_enrich_item_shrink_retry_recovers_on_400_and_silent_truncation` failed (`'[... middle truncated ...]'` missing).
    8. Disabled `enrich_item.py` summary-only fallback branch → `test_y10_enrich_item_fallbacks_summary_metadata_and_fixed_config_overflow` failed (RSS summary missing from fallback prompt).
    9. Disabled `enrich_item.py` metadata-only fallback branch → `test_y10_enrich_item_fallbacks_summary_metadata_and_fixed_config_overflow` failed (`assert 'config_overflow' is None`).
    10. Reverted fixed-section overflow escalation from `LLMConfigOverflowError` to raw `last_overflow` → `test_y10_enrich_item_fallbacks_summary_metadata_and_fixed_config_overflow` failed (`assert None == 'config_overflow'`).
    Restored all 10 paths; all tests pass and fixed lines are covered.
  - **Docs & checklist synced**: `docs/design/1d-llm-adapter-and-enrichment.md` (§4.2 step 5, §4.3 taxonomy, §5.3 estimator, §6.4 steps 3 & 5, `1d-T10`), `docs/review-checklist.md` (added `E5`).

- **`make check` summary (2026-11-30)**:
  - `ruff check` / `ruff format --check` / `mypy src`: all clean (70 source files, 125 formatted files).
  - Backend: **323 passed**, 2 deselected (`live_llm`), total coverage **92.77%** (gate ≥ 80%); all 26 critical modules ≥ 90% (`security/middleware.py` 92.47%, `llm/adapter.py` 92.73%, `llm/prompts.py` 95.76%, `worker/llm_slot.py` 91.45%, `worker/stages/enrich_item.py` 94.62%). Zero leftover scratch databases on `db-test`.
  - Client runner: **32 passed**, coverage **94.87%** (gate ≥ 90%).
  - Frontend: eslint, prettier, `tsc --noEmit` clean; **77 passed** (9 files), lines **92.29%**, branches **89.04%**; all critical (≥ 90%) and core (≥ 80%) coverage gates passed.

---

## Verification pass 3 (2026-11-30 — `Y-09`, `Y-10`)

- **Scope:** `b6fcacc` on `fix/1a-1e-user-test-y09` (27 files, over `9ccfd75`).
- **`make check`:** exit `0`.
  - Backend: 323 passed, 2 deselected; total coverage 92.76% (the resolution says 92.77%); all critical modules ≥ 90%. `worker/llm_slot.py` measured 91.14% against the 91.45% claimed; the test count matches.
  - Client runner: 32 passed, 94.87%. Frontend: 77 passed; gates passed.
- **Revert checks:** each path was disabled on its own, the cited test was run, and the file was restored and confirmed byte-identical (SHA-256). The tree was clean afterwards.

### Verdicts

| Finding | Verdict | Evidence |
| :--- | :--- | :--- |
| `Y-09` | ✅ resolved | 10 of 10 paths fail with the fix reverted (table below). New code never runs on an older schema: `make up` and `setup-server.sh` migrate before starting `api`/`worker`/`web`, and if code does start on an older schema, the API returns `503` and the worker (daemon loops and `run-once`) claims nothing. The client reads the `503` as "server reachable, sync failed, retry later", the same as the old `500` path, with no bisect and no data loss. |
| `Y-10` | ⚠️ partially resolved (test gap only) | 11 of 12 paths fail with the fix reverted; the one that doesn't is `Y-10-F1`. **Live check against the real model:** the LWN-style fixture prompt, built by the new code, counted 5,918 tokens on `qwen3.5:35b-a3b` (Ollama 0.40.18) against an estimate of 5,104. That's 16% under, but within the 6,512 budget and well below the 7,168 limit, so the original failure now succeeds on the first attempt without needing the retry. The old builder put about 13,300 bytes of the same table in the prompt; the new one keeps about 7,600. |

**`Y-09` revert results**

| Path reverted | Result with the revert |
| :--- | :--- |
| `make up` back to "start everything, then migrate" | `test_y09_make_up_and_migrate_run_migration_before_starting_services` fails |
| `setup-server.sh` starting `api` with `db` before the migration | `test_1d_ops_t04_compose_shared_image_and_setup_server_flows` fails |
| `/health` `behind` branch | `test_y09_api_health_and_sync_routes_return_503_when_behind_and_log_ahead` fails (`200 == 503`) |
| `SchemaVersionGuardMiddleware` check | the same test fails (`200 == 503`) |
| `run_worker_once` guard | `test_y09` worker test fails (`UndefinedColumn` reaches `poll_feed`) |
| daemon scheduler guard | fails (`1 == 0`, a schedule was dispatched) |
| daemon reaper guard | fails (a job's state was touched) |
| daemon I/O loop guard | fails (`UndefinedColumn` reaches `poll_feed`) |
| LLM slot daemon guard | fails (`UndefinedColumn`) |
| classifier: an older revision counted as `behind` | `test_y09_classify_schema_revisions_ok_behind_ahead` fails (`'ahead' == 'behind'`); an extra check |

**`Y-10` revert results**

| Path reverted | Result with the revert |
| :--- | :--- |
| the whole in-job recovery (`except ZeroDivisionError`, which restores the old dead-letter behaviour) | `test_y10` integration tests fail (`LLMContextLengthError` escapes) |
| shrunk-article retry branch | `test_y10_enrich_item_*` fails |
| summary-only fallback | fails (RSS summary missing from the fallback prompt) |
| metadata-only fallback | fails (`'config_overflow' is None`) |
| escalation to `LLMConfigOverflowError` | fails (raw overflow escapes) |
| density-aware estimator | `test_y10_dense_text_estimator_and_truncation` fails |
| retry-budget ratio scaling | fails (`1900 == 1763`) |
| summary-only ignores extracted text | fails (`DLA-4900-1` leaks into the prompt) |
| parsing the actual token count | fails |
| drift warning on the 400 path | fails (`0 == 1`) |
| `truncate_head_to_tokens` "tighten once" step | `test_y10_dense_text_estimator_and_truncation` fails (full suite run) |
| `truncate_head_tail_to_tokens` sizing with the density ratio, on its own | **passes**: the "tighten once" step compensates |
| `truncate_head_tail_to_tokens` "tighten once" step, on its own | **full suite passes (323)**: `Y-10-F1` |
| both head-and-tail changes together | fails (2 `test_y10` tests): the pair is covered, but the safety net alone isn't |

### Follow-ups

- **`Y-10-F1` (test-only):** the "tighten once" step in `truncate_head_tail_to_tokens` (`llm/prompts.py:232-241`) isn't covered by any test that fails without it. It's the safety net for an article whose kept head and tail are denser than the middle that was dropped: for example, prose in the middle with a version table at the start and a changelog at the end. The current fixture is uniformly dense, so the first sizing step already fits it. **Expected fix:** a unit test with a dense head and tail and a prose middle, asserting `estimate_tokens(result) <= max_tokens`. Show that it fails with only that step reverted (`tighter_bpt = bpt`).
- **`Y-09-F1` (owner-requested, 2026-11-30):** in `make up` (and the matching step of `setup-server.sh` when it re-runs over a running stack), stop the `worker` before the migrate step, so old code never processes jobs on a schema that's changing under it. **Invariant:** no worker, old or new, claims jobs while a migration is running. **Expected test:** extend `test_y09_make_up_and_migrate_run_migration_before_starting_services` (and `1d-ops-T04` if `setup-server.sh` changes) to assert `compose stop worker` comes before `compose run --rm -T api smartrss db migrate`, with the usual revert check. Update `README.md` and `1d-ops` §4 to match.

### Owner decisions

**Decided by the project owner (2026-11-30):** (1) `schema: ahead` stays **warn-only**, as recommended; (2) **add the worker stop** to `make up`, recorded as follow-up `Y-09-F1` above.

1. **When the database is *ahead* of the code (Antigravity's question):** today this is warn-only (`schema_ahead` in the log, `schema: "ahead"` on `/health`, and requests and jobs carry on).
   - **Recommendation:** keep it warn-only. A rollback over an additive migration usually works, and blocking it would turn an awkward rollback into a full outage.
2. **The old worker keeps running during the migration (new observation, found by code reading):**
   - **What happens:** in an upgrade, `make up` builds the images and starts `db` while the old `api` and `worker` containers are still running. Then it runs the migration, and only `docker compose up -d --wait` replaces those containers. So for the length of the migration, the old code processes jobs on a schema that's changing under it.
   - **Effect:** for additive migrations like `0006` this is harmless in practice, apart from a narrow race in the backfill: items the old worker extracts during the migration miss the `0006` backfill of `extracted_body_hash`. Once the old code also carries the guard, it will see the new revision as `ahead`, which is warn-only, so it carries on.
   - **Invariant:** the finding's invariant (new code never on an older schema) holds. This is the reverse case.
   - **Recommendation:** add `docker compose stop worker` before the migrate step in `make up`. That's a Nit, cheap, with no effect on a fresh install. Owner's call whether to include it with `Y-10-F1` or leave it.

### Observations (no action required)

- `db/schema_version.py` is at 89% coverage. The uncovered lines are the generic-exception branch, which returns `error` and doesn't block. It isn't in `CRITICAL_MODULES`, and none of the approved designs list it as critical, so the 80% overall gate applies.
- The `1d` design, the `1d-ops` design, `README.md`, `review-checklist.md` (`D8`, `E5`) and the `docs/README.md` row are all updated. No duplicate rows; no stray untracked files other than `.env.1a-1c` (secrets; stays out of git).
- After deployment, re-enriching LWN's "Security updates for Monday" (`1c7563c5…`) should succeed. This stays on the carried-forward checklist.

**Result:** `Y-09` ✅, `Y-10` ⚠️ (test-only follow-up `Y-10-F1`). Status: **`Addressed — verification found follow-ups`**. Hand back to Antigravity (`address-review-findings`) for `Y-10-F1` and `Y-09-F1`.

---

## Follow-up Resolutions (Pass 3 — 2026-11-30 — Antigravity)

- **`Y-10-F1` (test-only)** — Fixed. Added `test_y10_f1_truncate_head_tail_tightens_dense_ends_around_prose_middle` (`backend/tests/unit/test_1a_1e_user_test_y_findings.py:1073-1109`) using an article with a dense version table at the head, a long English prose middle (so the whole-document ratio stays `3.5` bytes/token), and a dense changelog at the tail (`2.0` bytes/token), asserting `estimate_tokens(result) <= max_tokens` (`800`).
  - **Evidence:** Reverted only the tighten-once step in `backend/src/smartrss/llm/prompts.py:234` (`tighter_bpt = bpt`) → `test_y10_f1_truncate_head_tail_tightens_dense_ends_around_prose_middle` failed (`AssertionError: assert 1400 <= 800`); restored byte-identically, passed. Fixed lines (`prompts.py:232-241`) covered (`prompts.py` 95.76%).

- **`Y-09-F1` (owner-requested)** — Fixed. Added `docker compose stop worker` before `docker compose up -d --wait db` and `docker compose run --rm -T api smartrss db migrate` in both `Makefile:98-105` (`up` target) and `scripts/setup-server.sh:340-353` (step 4), ensuring neither old nor new workers claim jobs while migrations apply (verified with live `docker compose --dry-run stop worker` in both `COMPOSE_PROFILES=` and `COMPOSE_PROFILES=daemon` modes: exit `0`).
  - **Tests:** Extended `test_y09_make_up_and_migrate_run_migration_before_starting_services` (`backend/tests/unit/test_1a_1e_user_test_y_findings.py:772-779`) and `test_1d_ops_t04_compose_shared_image_and_setup_server_flows` (`backend/tests/unit/test_1d_ops_setup_and_backup.py:451-460`) to assert `compose build api web < compose stop worker < compose up -d --wait db < compose run --rm -T api smartrss db migrate < ... < compose up -d --wait`.
  - **Evidence:**
    1. Removed `docker compose stop worker` from `Makefile` → `test_y09_make_up_and_migrate_run_migration_before_starting_services` failed (`ValueError: 'compose stop worker' is not in list`); restored byte-identically, passed.
    2. Removed `docker compose stop worker` from `scripts/setup-server.sh` → `test_1d_ops_t04_compose_shared_image_and_setup_server_flows` failed (`ValueError: 'compose stop worker' is not in list`); restored byte-identically, passed.
  - **Docs & checklist synced:** `README.md`, `docs/design/1d-ops-setup-and-cli.md` (§1, §4 step 4, `1d-ops-T04`), `docs/review-checklist.md` (`D8`).

- **`make check` summary (2026-11-30, post-follow-ups)**:
  - `ruff check` / `ruff format --check` / `mypy src`: all clean (70 source files, 125 formatted files).
  - Backend: **324 passed**, 2 deselected (`live_llm`), total coverage **92.76%** (gate ≥ 80%); all 26 critical modules ≥ 90% (`llm/prompts.py` 95.76%, `worker/llm_slot.py` 91.14%, `worker/stages/enrich_item.py` 94.62%).
  - Client runner: **32 passed**, coverage **94.87%** (gate ≥ 90%).
  - Frontend: eslint, prettier, `tsc --noEmit` clean; **77 passed** (9 files), lines **92.29%**, branches **89.04%**; all critical (≥ 90%) and core (≥ 80%) coverage gates passed.

---

## Verification pass 4 (2026-11-30 — `Y-09-F1`, `Y-10-F1`)

- **Scope:** `e156798` (over `c6831ef`): `Makefile`, `scripts/setup-server.sh`, two test files, `README.md`, `1d-ops` design, `review-checklist.md` (`D8`), and the review. No change under `backend/src`; the `Y-10-F1` change is test-only.
- **`make check`:** exit `0`.
  - Backend: **324 passed** (323 + the new `Y-10-F1` test), 2 deselected; total coverage 92.79% (the resolution says 92.76%); all critical modules ≥ 90% (`llm/prompts.py` 95.76%).
  - Client runner: 32 passed, 94.87%. Frontend: 77 passed; gates passed.
- **`docker compose --dry-run stop worker`:** exit `0` with `COMPOSE_PROFILES` empty (cron mode, where `worker` is outside the active profile) and with `daemon`. A fresh install or a cron-mode host doesn't fail on the new step.

| Follow-up | Verdict | Evidence (each revert run on its own; files restored byte-identical by SHA-256) |
| :--- | :--- | :--- |
| `Y-09-F1` | ✅ resolved | `Makefile`: removing `stop worker` → `test_y09_make_up_and_migrate_run_migration_before_starting_services` fails (`not in list`); moving it *after* the migration → the same test fails (`assert 3 < 1`), so the test checks the order, not just the presence. `setup-server.sh`: removing it → `test_1d_ops_t04_compose_shared_image_and_setup_server_flows` fails; moving it after the migration → fails. `README.md`, `1d-ops` §1, §4 step 4 and `1d-ops-T04`, and checklist `D8` all updated. |
| `Y-10-F1` | ✅ resolved | New `test_y10_f1_truncate_head_tail_tightens_dense_ends_around_prose_middle`: dense table head, long prose middle (the whole article measures 3.5 bytes/token), dense changelog tail. With only the "tighten once" step reverted (`tighter_bpt = bpt`), it fails (`assert 1400 <= 800`). That step was the one path in pass 3 that the full suite didn't catch. |

- **Observation (no action):** in cron mode, `docker compose stop worker` doesn't stop a `docker compose run worker` already started by the systemd timer. A run-once that starts during the migration uses the new image and is refused by the `Y-09` schema guard (`schema_behind`, exit `1`), so it can't run on the old schema. One already in progress finishes on old code, the same window as before for cron mode. That's acceptable at single-user scale.
- **Drift checks:** the `docs/README.md` row and the status header agree. The root `README.md` `Current Implementation` line is unchanged, which is correct: this review doesn't change milestone status. No untracked files apart from `.env.1a-1c` (secrets; stays out of git).

**Result:** `Y-09-F1` ✅ and `Y-10-F1` ✅. With pass 3, every finding `Y-01`–`Y-10` and every follow-up is resolved. Status: **`Verified (2026-11-30)`**. The `Y-09`/`Y-10` fixes are ready for the owner's approval decision; after that, the branch can go to a PR and merge.

**Owner decision (2026-11-30):** the project owner approved the `Y-09` and `Y-10` fixes (with follow-ups `Y-09-F1` and `Y-10-F1`) after verification pass 4. All `Y-01`–`Y-10` fixes are now approved.
