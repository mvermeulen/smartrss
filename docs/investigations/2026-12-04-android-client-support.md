# Investigation: Android Client Support (Phase 2), Including Podcast Downloads and Playback

- **Date:** 2026-12-04
- **Author:** Claude Code (Opus 5.5), at the project owner's request
- **Status:** Paused at a checkpoint (2026-12-04, see §10). Owner decisions from rounds 1–3 are recorded in §2. The toolchain is installed on loveland (§7). C1 and C5 (§9) are still open. No experiments have run yet (§8). Next: the owner connects the phone over `adb`, then step 2-0 runs.
- **Starting points from the owner:**
  1. Downloading podcasts to the device may matter more on Android than it did on the laptop.
  2. The Android device is expected to be on the internet, but not always on the home LAN. This is the same model as the laptop.
  3. Find the alternatives and trade-offs, and break the work into many small steps rather than one big implementation.
- **Related:**
  - [ADR 0002](../decisions/0002-native-sync-api-and-detached-client-model.md): native Sync API; Phase 2 Android via Capacitor or Kotlin.
  - [ADR 0005](../decisions/0005-phase1-client-origin-and-offline-shell.md): stable secure origin; the client caches **metadata only**; the UI is "Capacitor-friendly".
  - [ADR 0006](../decisions/0006-lan-security-ssrf-and-content-isolation.md): `Host` and CORS allow-lists, pairing, CSP.
  - [ADR 0007](../decisions/0007-host-native-transcriber-and-audio-cache-boundary.md): the server audio cache is never served to clients.
  - [Audio investigation](2026-12-03-audio-podcast-support.md) §6.5 (P-a to P-d) and DP-6: offline audio is parked as "an ADR 0005 revision, most natural for Android".
  - [`requirements.md`](../requirements.md) §6 Phase 2 and §7 open question 2 (Capacitor vs Kotlin).

---

## 1. The problem in one paragraph

SmartRSS today has one real client: the React, Dexie and Service Worker SPA. It runs from a `localhost` runner on Ubuntu, syncs with the home server over LAN HTTP using a per-device bearer token, and works detached from the server afterwards. Phase 2 asks for the same on Android. Android adds three hard problems the laptop never had:
- **plain-HTTP LAN calls** from an app whose WebView origin is `https://`;
- **background work**: Android kills WebViews, so syncing and downloading in the background need native code;
- **media**: playback that survives the screen turning off needs an Android foreground media service, and an `<audio>` tag in a WebView can't provide one.

Podcasts are the feature that turns those problems from optional into required.

## 2. Owner decisions so far (2026-12-04)

| # | Question | Decision | Consequence |
|---|---|---|---|
| A1 | What does the phone do off the LAN? | **Sync on home Wi-Fi only.** It works detached from its local cache otherwise. | No change to the no-VPN guardrail. Leave a seam for remote sync later; don't design it now. |
| A2 | Where do downloaded episodes come from? | **From the publisher, fetched by the phone.** | The server decides *what* to download; the phone fetches `enclosure_url` over any internet connection. ADR 0007 still holds: the server cache is never served to clients. |
| A3 | Where do you listen? | **An in-app player.** | Needs a native Media3 `MediaSessionService` (background playback, lock screen, headset and Bluetooth controls). |
| A4 | What should the phone be good for first? | **Reading and triage at parity with the laptop.** | Podcast steps come after the reader steps. |
| B1 | How is the app built? | **Capacitor wrapping the existing UI, plus small native Kotlin plugins.** | Resolves `requirements.md` §7 question 2. Needs an ADR. |
| B2 | How are builds installed? | **`adb` sideload from loveland**, built with the command-line SDK. | No Play Store, no Android Studio. Self-update can be a later step. |
| B3 | Does playback state sync? | **Yes:** position and played/finished sync between devices. | New synced fields and a new mutation with per-field LWW. The laptop could add a player later. |
| B4 | How are downloads chosen? | **By hand first; automatic rules later.** | The download step stays small. Auto-download is its own later step. |
| C2 | Sync while the app is closed? | **Sync on open, resume and network change (S-1) first.** Add the background pull prefetch (S-2, step 2g) only if stale data hurts in use. | No native sync code in the first milestone. |
| C3 | How do steps map to reviewed milestones? | **Group into about four milestones**, with the small steps as ordered tasks inside each (§5.1). | About eight reviews instead of sixteen. |
| C4 | What happens when an episode finishes? | **It marks the item read (a setting, on by default).** Listening as implicit feedback waits for Phase 3. | 2c defines the completion → `item_set_state` rule. |
| C6 | Is the server address fixed? | **Yes: `10.0.0.64` is a DHCP reservation.** | Pair against `http://10.0.0.64:8080`, which stays editable in Settings. X-B6 is reduced to an mDNS check only. |

## 3. What exists today that Android can reuse

| Area | Today | Reuse on Android |
|---|---|---|
| UI | React 19, Tailwind and Vite, about 31k lines of TypeScript in `frontend/src` | Wrapped as is. Needs a mobile layout pass (single pane, back button, touch targets). |
| HTTP | `SmartRSSApiClient(apiOrigin, token, fetchImpl?)` (`frontend/src/api/client.ts:203`). The probe and sync engine also take a `fetchImpl` | Inject a native-HTTP `fetch` (CapacitorHttp). This avoids mixed-content blocks without touching call sites. |
| Local store | Dexie (IndexedDB): items and base tables, outbox, 48-hour replay journal, transcripts (LRU 50) | Runs unchanged inside the WebView. Whether the store survives app updates and storage pressure must be checked (X-B3). |
| Offline shell | Service Worker plus `navigator.storage.persist()` | Not needed in Capacitor, which serves the bundle from the APK. Skip SW registration on native, and keep the persist warning only where it means something. |
| Pairing | One-time code to a bearer token | Same flow. Scanning a QR code with the camera is a later nicety. |
| Server security | `ALLOWED_HOSTS`, `CORS_ALLOW_ORIGINS` (no wildcard) | Native HTTP sends no browser `Origin`, so CORS doesn't apply. The `Host` must still be on the allow-list (it already is for `10.0.0.64`). |
| Link handoff | 21 `window.open` / `target=_blank` sites | Route them through one helper that calls Capacitor `Browser` (Custom Tabs) or the system browser on native. |
| Podcast data | `enclosure_url`, `enclosure_type`, digest `timestamp_seconds`, transcripts on demand (`1h`, `1i`) | The player seeks from these. A transcript for a downloaded episode should be cached with it. |

## 4. Alternatives and trade-offs

### 4.1 App shape (decided: B1)

| Option | For | Against |
|---|---|---|
| **Capacitor plus Kotlin plugins (chosen)** | One UI and one sync engine for both clients, so each milestone's UI work lands on the phone almost for free. Native plugins only where Android requires them (HTTP, downloads, media, background). | Two runtimes to debug. The JavaScript sync engine can't run while the app is closed (§4.3). |
| Native Kotlin (Compose, Room, WorkManager, Media3) | The best Android behaviour, including true background sync. | Rewrites the UI, sync engine, outbox, replay journal and local search, then keeps two clients in step for every milestone. Doubles the review surface. |
| Installable PWA | Almost no packaging. | Needs HTTPS on the LAN (a local CA trusted on the phone). Weak background work and no reliable background audio. Rejected. |
| Trusted Web Activity | Play Store friendly. | Same limits as a PWA. Rejected. |

### 4.2 Reaching the server over plain LAN HTTP

Capacitor serves the app from `https://localhost`, so WebView `fetch` to `http://10.0.0.64:8080` is blocked as mixed content.

| Option | Notes |
|---|---|
| **CapacitorHttp (native) plus `networkSecurityConfig` cleartext scoped to the server host (lean)** | Matches ADR 0002 and 0005. Inject it as `fetchImpl`. Open check: does a `<domain>` entry match an IP literal, or does cleartext have to be allowed more widely? (X-B2) |
| `androidScheme: "http"` | The WebView origin becomes plain HTTP, which loses the secure-context APIs. Not preferred. |
| HTTPS on the LAN with a local CA | Cleanest web model, but this is the CA management ADR 0005 avoided. |

Also needed: **a stable server address**. Is `10.0.0.64` a DHCP reservation? Android resolves mDNS `.local` names only partly. The paired address should be editable in Settings.

### 4.3 Sync while the app is closed (decided: C2, S-1 first)

The sync engine lives in JavaScript and IndexedDB. Android's `WorkManager` can wake native code, but it can't wake the WebView.

| Option | For | Against |
|---|---|---|
| **S-1: Sync on open, resume and network change, and periodically while open (lean for the first step)** | No new sync code. The reader is never stale once opened at home. | If you leave home without opening the app, the phone has old data. |
| S-2: S-1 plus a native **pull prefetch**. WorkManager (unmetered, on home Wi-Fi) fetches `sync/pull` pages into files using a watermark mirrored from JavaScript. JavaScript applies them on the next open. | Fresh data without opening the app, and push stays in JavaScript, so the outbox can't be corrupted. | New critical-path code: the cursor mirror, ordering, and the `epoch_mismatch`/`resync_required` cases. Needs tests to the ≥ 90 % bar. |
| S-3: Capacitor Background Runner | Runs JavaScript in the background. | A separate, limited runtime with no IndexedDB. Would still need a native store. |
| S-4: Native Kotlin sync engine | True background sync. | A second implementation of the most invariant-heavy code in the project. |

Podcast **downloads** don't depend on this choice. They are native WorkManager jobs that the JavaScript side queues while the app is open, and they finish in the background.

### 4.4 Detecting "home"

- **Lean:** reuse `probeServerReachability` (`frontend/src/sync/probe.ts`). Home means the paired server answers `/api/v1/health` with the expected `instance_epoch`. This needs no permissions.
- Matching the Wi-Fi SSID on Android 10+ needs location permission. Not preferred.

### 4.5 Podcast downloads on the phone (decided: A2, B4)

- **Fetcher:** a Kotlin plugin running a WorkManager job. It uses OkHttp and streams into app-private storage (`filesDir/episodes/<item_id>.<ext>`). It can resume with `Range`, is cancellable, and reports progress to JavaScript. Android's `DownloadManager` is not preferred: it writes to shared storage and gives less control over limits.
- **Constraints (settings):** Wi-Fi only by default (`NetworkType.UNMETERED`), an optional charging requirement, a per-episode byte cap (reuse the `1i` default), and a total storage cap.
- **Client-side safety:** this is not `SafeHttpClient`, but the same untrusted-URL rules apply on a smaller scale:
  - allow `http(s)` only;
  - refuse private, loopback and link-local destinations, so a hostile feed can't make the phone poke the home router;
  - check audio magic bytes.

  Redirects are followed by OkHttp, with each hop re-checked.
- **Tracking prefixes:** `1i` already strips analytics redirect prefixes on the server. The sync surface could carry a server-cleaned `download_url` so the phone skips podtrac and chartable. This is cheap, and it's a privacy gain.
- **Local state:** a Dexie `downloads` table holding `item_id`, `status`, `bytes`, `path`, `downloaded_at` and `last_played_at`. This is **device-local, not synced**. The native side is the source of truth for the files.
- **Transcripts:** when an episode is downloaded, also cache its transcript (the existing on-demand endpoint), so the Transcript view and seeking work offline.
- **ADR impact:** ADR 0005 says the client caches metadata only. The Android client now keeps audio files. This needs an ADR amendment scoped to Android audio. ADR 0007 is unaffected, because the server cache is still never served.

### 4.6 The player (decided: A3)

| Option | Notes |
|---|---|
| **Media3 ExoPlayer in a `MediaSessionService`, as a Capacitor plugin (lean)** | Background playback, lock-screen and notification controls, headset and Bluetooth buttons, audio focus, and speed control. Android Auto is nearly free later. Plays the local file, or streams from the publisher when the episode isn't downloaded (a setting can require Wi-Fi). The WebView CSP doesn't change, because playback happens natively. |
| `<audio>` in the WebView | Dies in the background and has no media session. Rejected for Android. A laptop player (P-b) could still use it. |
| Third-party plugin | Few are maintained well enough for Media3. Owning about 500 lines of Kotlin is safer. |

The UI adds:
- a mini-player bar and a full player sheet;
- seeking from `▶ HH:MM:SS` digest timestamps and transcript paragraphs (on native these call the plugin instead of opening `enclosure_url#t=`);
- "Download", "Play" and "Remove download" on audio items.

### 4.7 Playback state sync (decided: B3)

Sketch for discussion, not a design:
- **New synced fields** (on `items` or a 1:1 `item_playback` table): `playback_position_seconds`, `playback_duration_seconds`, `playback_completed_at`, `playback_updated_at`.
- **New mutation** `item_set_playback`, using per-field LWW with the clamped client timestamp. The outbox **coalesces** position updates per item, so a long listen doesn't flood the outbox. Reports go out on pause, every 30–60 s, on completion and on seek.
- **Open policy questions (§9):**
  - Does finishing an episode mark the item read?
  - Is "listened past X %" an implicit positive feedback signal? Phase 3 lists "optional implicit feedback signals".
  - Should the laptop show "▶ 34:12 of 1:12:05 listened" before it has a player?
- This step is **server plus existing web client only** and can be built and reviewed before any Android code. It's a good parallel track.

## 5. Proposed small steps

Each step is small enough for a short design and a short implementation review. Steps marked ∥ can run in parallel with the Android track.

| Step | Scope | Needs Android? | Proves |
|---|---|---|---|
| **2-0 Toolchain and spike** *(experiments, not a milestone)* | Install the SDK on loveland (§7). Run `npx cap add android`, build a debug APK, sideload it, and load the existing UI against the LAN API through CapacitorHttp. Run X-B1 to X-B6. | Yes | The approach works end to end before anything is designed. |
| **2a Android shell and pairing** | `android/` Capacitor project; a `fetchImpl` native adapter; cleartext scoped to the server; SW disabled on native; pairing by typing the code; an editable server address; sync on open, resume and network change (S-1); `make android-apk` / `make android-install`; device label "Android". | Yes | You can pair the phone, sync at home, read detached, mark read offline, and see no lost mutations when back home. |
| **2b Mobile reader UX** | Responsive single-pane list → detail; the Android back button; touch targets; one link-handoff helper (Custom Tabs); a Playwright pass at mobile viewport sizes (∥ on the laptop SPA). | Partly | Reading and triage parity (A4). |
| **2c ∥ Playback state model** | Server fields and migration; the `item_set_playback` mutation with coalescing; sync surface and LWW tests; the laptop shows listened progress (read-only); an optional cleaned `download_url` in the sync surface. | No | B3 works across devices before the player exists. |
| **2d Manual episode download** | Kotlin download plugin (WorkManager, OkHttp, limits, private-IP guard, resume); Dexie `downloads`; Download, Remove and storage-used UI; transcript cached with the episode; ADR 0005 amendment. | Yes | A2 plus the first half of the podcast goal. |
| **2e In-app player** | Media3 `MediaSessionService` plugin; mini-player; seeking from digest and transcript timestamps; position reports into 2c. | Yes | A3. |
| **2f Auto-download rules** | Rules (feed, tier ≥ N, starred), Wi-Fi and charging constraints, storage cap, delete after played or N days. They run after each home sync and queue native jobs. | Yes | B4 "later". |
| **2g Background pull prefetch** *(only if S-1 isn't enough after use)* | S-2 from §4.3. | Yes | Fresh data without opening the app. |
| Later candidates | QR pairing with the camera; self-update APK served on the LAN; Android Auto; a laptop `<audio>` player (P-b) using the 2c fields; a share-to-SmartRSS intent (subscribe to a feed from the browser). | — | — |

**Order:** 2-0 → 2a → 2b, with 2c running in parallel. Then 2d → 2e → 2f, and 2g only if needed.

### 5.1 Reviewed milestones (C3)

| Milestone | Steps | Notes |
|---|---|---|
| **2A Android Reader** | 2a, 2b | The first Android code. Also carries ADR 0008. |
| **2B Playback State** ∥ | 2c | Server and laptop only. It can start design while 2A is in progress. |
| **2C Podcasts on Android** | 2d, 2e | Carries the ADR 0005 amendment (audio on Android). |
| **2D Download Automation** | 2f (+ 2g if needed) | Gated on real use of 2C. |

**ADRs expected:**
- **0008 Android client:** Capacitor plus native plugins; native HTTP and cleartext scope; token storage (IndexedDB vs Android Keystore-backed storage); foreground-only JavaScript sync.
- **An ADR 0005 amendment** (or a section of 0008): Android may keep episode audio files and their transcripts.

**Requirements:** the §6 Phase 2 row should be rewritten. "WorkManager home-Wi-Fi background sync" becomes foreground sync plus native background downloads. Podcast requirements are added (`FR-AND-*` / `FR-POD-*`).

## 6. Risks

- **WebView storage durability:** can Android clear WebView IndexedDB under storage pressure or on reinstall? An unsynced outbox would be lost. Mitigations: test it (X-B3), push the outbox eagerly whenever the server is reachable, and show the outbox count in the UI.
- **The bearer token is in IndexedDB** inside an app-private sandbox. That's acceptable on a single-user device. Keystore-backed storage is an option to decide in ADR 0008.
- **Process overhead:** eight small milestones mean sixteen reviews. See question C3 in §9.
- **The server address changes:** if the address is pinned in the APK or on pairing, a DHCP change strands the phone. Make it editable (2a).

## 7. Toolchain to install on loveland (for 2-0)

loveland runs Ubuntu 26.04.1 with Node 22.22 and `/dev/kvm` present.

**Installed on 2026-12-04:**
- JDK `21.0.13.1`;
- the SDK at `~/Android/Sdk`, containing `platform-tools` r37.0.1, `platforms;android-35` and `build-tools;35.0.0`;
- licenses accepted.

The SDK packages came from Ubuntu's `sdkmanager` package (`/usr/bin/sdkmanager`). That is F-Droid's Python reimplementation, which verifies downloads against F-Droid's transparency log. It replaces Google's `cmdline-tools` zip for installing packages. It has no `avdmanager`, so the emulator path below needs Google's `cmdline-tools` if it's ever wanted.

```bash
# 1. JDK 21 (Android Gradle Plugin 8.x needs 17+; 21 is current LTS)
sudo apt install openjdk-21-jdk-headless sdkmanager

# 2. SDK location (sdkmanager's default; it must exist before the first run)
mkdir -p ~/Android/Sdk

# 3. Environment (~/.bashrc). Gradle needs ANDROID_HOME (or sdk.dir in local.properties)
export ANDROID_HOME=$HOME/Android/Sdk
export PATH=$PATH:$ANDROID_HOME/platform-tools

# 4. SDK packages (match compileSdk/targetSdk to what the current Capacitor major requires;
#    the Android Gradle Plugin can also fetch a missing platform itself, since licenses are accepted)
sdkmanager --licenses
sdkmanager "platform-tools" "platforms;android-35" "build-tools;35.0.0"

# 5. Optional emulator (not needed with a real phone): requires Google's cmdline-tools
#    for avdmanager, plus `sudo usermod -aG kvm $USER`
```

- **Gradle:** comes from the project's Gradle wrapper. Don't install it separately.
- **`adb`:** comes from `platform-tools`. Use it rather than the older apt `adb` package.
- **Capacitor:** added later as npm dev dependencies of `frontend/` (`@capacitor/core`, `@capacitor/cli`, `@capacitor/android`, `@capacitor/browser`). Nothing system-wide.
- **On the phone:** enable Developer options → USB debugging, or Wireless debugging and pair with `adb pair <ip>:<port>`.

## 8. Experiments for step 2-0

| ID | Experiment | Answers |
|---|---|---|
| X-B1 | Build a debug APK of the current frontend wrapped by Capacitor, and sideload it to the phone | The toolchain and build time; APK size |
| X-B2 | CapacitorHttp to `http://10.0.0.64:8080` with `networkSecurityConfig` scoped to the IP; pair; push and pull | Mixed content, cleartext scope, `Host` allow-list, and the CORS-free native path |
| X-B3 | Write 10k items to Dexie, then `adb install -r` an update, force-stop, and clear cache (not data) | Whether IndexedDB survives in the WebView, and the storage limits |
| X-B4 | Screenshots of the current SPA at 412×915 (Playwright mobile emulation, runs on the laptop SPA now) | How large step 2b is |
| X-B5 | A minimal Media3 service playing a Substack enclosure (307 → CDN) and a podtrac-prefixed one, with the screen off | Background playback and redirect handling |
| X-B6 | Does `loveland.local` resolve on the phone? (`10.0.0.64` is reserved, C6) | Whether a name can replace the IP |

## 9. Open questions for the owner

| # | Question | Lean |
|---|---|---|
| C1 | Which phone, which Android version, and how much free storage? | — |
| C5 | Should the laptop also get a player (P-b), or just show listened progress? | Progress only for now |

## 10. Checkpoint (2026-12-04)

**Done:**
- Three rounds of owner decisions: A1–A4, B1–B4, and C2, C3, C4 and C6 (§2).
- Alternatives and trade-offs (§4).
- Small steps 2-0 and 2a–2g, grouped into reviewed milestones 2A–2D (§5, §5.1).
- The toolchain on loveland (§7):
  - JDK `21.0.13.1`;
  - `~/Android/Sdk` with `platform-tools` r37.0.1, `platforms;android-35` and `build-tools;35.0.0`;
  - licenses accepted.

**Not done yet:**

| # | Item | Who |
|---|---|---|
| 1 | Add `ANDROID_HOME=$HOME/Android/Sdk` and `$ANDROID_HOME/platform-tools` on `PATH` to `~/.bashrc`. Neither is set in any profile yet. | Owner |
| 2 | On the phone, turn on Developer options → USB debugging (or Wireless debugging). Connect it, accept the debugging prompt, and confirm `adb devices` lists it as `device`. (As of 2026-12-04 the adb daemon ran with no device attached.) | Owner |
| 3 | Answer C1 (phone model, Android version, free storage) and C5 (laptop player or progress only). | Owner |
| 4 | Step 2-0 spike: X-B1 to X-B6 (§8). Leaning: keep the spike under `experiments/android-spike/` so `frontend/` is untouched before the 2A design. Record the results in a new §11. X-B4 (mobile-viewport screenshots) needs no phone and can run any time. | Claude Code, after items 1–2 |
| 5 | After 2-0: draft the Phase 2 requirements (`FR-AND-*`, `FR-POD-*`, rewriting the §6 Phase 2 row and closing §7 question 2) for owner approval. Then ADR 0008 and the 2A design (Antigravity). | Claude Code, then Antigravity |

