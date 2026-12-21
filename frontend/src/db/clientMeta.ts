/** Typed helpers for Dexie `client_meta` singleton rows and StorageManager persistence. */

import type { HealthVersionResult } from "../sync/probe";
import { MAX_FUTURE_CLOCK_SKEW_MS } from "../sync/version";
import type { SyncAppSettingsDTO, SyncInterestProfileDTO } from "../types/sync";
import type { StoragePersistenceStatus, UiPrefs } from "../types/ui";
import type {
  AuthMeta,
  FeedbackClockMeta,
  FullResyncRequestMeta,
  ServerVersionMeta,
  SmartRSSDB,
  SyncCursorMeta,
} from "./schema";

export type { FullResyncRequestMeta, ServerVersionMeta };

export const DEFAULT_SYNC_META: SyncCursorMeta = {
  instance_epoch: null,
  sync_cursor: null,
  active_gen: 0,
  last_sync_at: null,
  last_server_now: null,
  clock_drift_ms: 0,
};

export const DEFAULT_UI_PREFS: UiPrefs = {
  theme: "system",
  default_sort: "relevance",
  density: "comfortable",
  auto_mark_read_on_select: false,
  groupClusters: true,
  scope_read_filter: "all",
};

export async function getAuthMeta(db: SmartRSSDB): Promise<AuthMeta | null> {
  const row = await db.client_meta.get("auth");
  return (row?.value as AuthMeta | null | undefined) ?? null;
}

export async function setAuthMeta(db: SmartRSSDB, auth: AuthMeta): Promise<void> {
  await db.client_meta.put({ key: "auth", value: auth });
}

export async function getSyncMeta(db: SmartRSSDB): Promise<SyncCursorMeta> {
  const row = await db.client_meta.get("sync");
  return (row?.value as SyncCursorMeta | undefined) ?? { ...DEFAULT_SYNC_META };
}

export async function setSyncMeta(db: SmartRSSDB, meta: SyncCursorMeta): Promise<void> {
  await db.client_meta.put({ key: "sync", value: meta });
}

export async function getFullResyncRequest(db: SmartRSSDB): Promise<FullResyncRequestMeta | null> {
  const row = await db.client_meta.get("full_resync_requested");
  return (row?.value as FullResyncRequestMeta | null | undefined) ?? null;
}

export async function setFullResyncRequest(
  db: SmartRSSDB,
  req: FullResyncRequestMeta,
): Promise<void> {
  await db.client_meta.put({ key: "full_resync_requested", value: req });
}

export async function clearFullResyncRequest(db: SmartRSSDB): Promise<void> {
  await db.client_meta.delete("full_resync_requested");
}

export async function getAppSettingsMeta(db: SmartRSSDB): Promise<SyncAppSettingsDTO | null> {
  const row = await db.client_meta.get("app_settings");
  return (row?.value as SyncAppSettingsDTO | null | undefined) ?? null;
}

export async function setAppSettingsMeta(
  db: SmartRSSDB,
  settings: SyncAppSettingsDTO | null,
): Promise<void> {
  await db.client_meta.put({ key: "app_settings", value: settings });
}

export async function getInterestProfileMeta(
  db: SmartRSSDB,
): Promise<SyncInterestProfileDTO | null> {
  const row = await db.client_meta.get("interest_profile");
  return (row?.value as SyncInterestProfileDTO | null | undefined) ?? null;
}

export async function setInterestProfileMeta(
  db: SmartRSSDB,
  profile: SyncInterestProfileDTO | null,
): Promise<void> {
  await db.client_meta.put({ key: "interest_profile", value: profile });
}

export async function getUiPrefs(db: SmartRSSDB): Promise<UiPrefs> {
  const row = await db.client_meta.get("ui_prefs");
  return {
    ...DEFAULT_UI_PREFS,
    ...((row?.value as Partial<UiPrefs> | undefined) ?? {}),
  };
}

export async function setUiPrefs(db: SmartRSSDB, prefs: UiPrefs): Promise<void> {
  await db.client_meta.put({ key: "ui_prefs", value: prefs });
}

export const DEFAULT_FEEDBACK_CLOCK: FeedbackClockMeta = {
  feedback_seq: 0,
  last_client_ts_ms: 0,
};

export async function getFeedbackClockMeta(db: SmartRSSDB): Promise<FeedbackClockMeta> {
  const row = await db.client_meta.get("feedback_clock");
  const val = row?.value as Partial<FeedbackClockMeta> | undefined;
  return {
    feedback_seq: typeof val?.feedback_seq === "number" ? val.feedback_seq : 0,
    last_client_ts_ms: typeof val?.last_client_ts_ms === "number" ? val.last_client_ts_ms : 0,
  };
}

export async function setFeedbackClockMeta(
  db: SmartRSSDB,
  clock: FeedbackClockMeta,
): Promise<void> {
  await db.client_meta.put({ key: "feedback_clock", value: clock });
}

export async function getServerVersionMeta(db: SmartRSSDB): Promise<ServerVersionMeta | null> {
  const row = await db.client_meta.get("server_version");
  const val = row?.value as Partial<ServerVersionMeta> | null | undefined;
  if (
    !val ||
    typeof val.version !== "string" ||
    typeof val.observed_at !== "string" ||
    typeof val.api_origin !== "string"
  ) {
    return null;
  }
  return {
    version: val.version,
    observed_at: val.observed_at,
    api_origin: val.api_origin,
    last_attempt_ok: typeof val.last_attempt_ok === "boolean" ? val.last_attempt_ok : true,
    last_attempt_at:
      typeof val.last_attempt_at === "string" ? val.last_attempt_at : val.observed_at,
  };
}

export async function setServerVersionMeta(db: SmartRSSDB, meta: ServerVersionMeta): Promise<void> {
  await db.client_meta.put({ key: "server_version", value: meta });
}

export async function clearServerVersionMeta(db: SmartRSSDB): Promise<void> {
  await db.client_meta.delete("server_version");
}

/**
 * Single transactional updater for `client_meta["server_version"]` (VD-D03, VR-03, VR-09, N-1).
 *
 * Uses a single `rw` transaction on `client_meta` and ignores stale out-of-order attempts whose
 * `attemptStartedAtMs` predates the stored `last_attempt_at` for the same `api_origin`.
 */
export async function applyHealthVersionResult(
  db: SmartRSSDB,
  apiOrigin: string,
  result: HealthVersionResult,
  nowMs = Date.now(),
  attemptStartedAtMs = nowMs,
): Promise<void> {
  const nowIso = new Date(nowMs).toISOString();
  const attemptIso = new Date(attemptStartedAtMs).toISOString();
  await db.transaction("rw", db.client_meta, async () => {
    const existing = await getServerVersionMeta(db);
    if (existing && existing.api_origin === apiOrigin) {
      const existingAttemptMs = Date.parse(existing.last_attempt_at);
      // VI-01: A stored timestamp in the future relative to the writer's clock (beyond 5 s slack)
      // comes from a clock that ran ahead and must never suppress newer updates.
      const storedTimestampIsPlausible =
        !Number.isNaN(existingAttemptMs) && existingAttemptMs <= nowMs + MAX_FUTURE_CLOCK_SKEW_MS;
      if (storedTimestampIsPlausible && existingAttemptMs > attemptStartedAtMs) {
        return;
      }
    }

    if (result.kind === "version") {
      await setServerVersionMeta(db, {
        version: result.value,
        observed_at: nowIso,
        api_origin: apiOrigin,
        last_attempt_ok: true,
        last_attempt_at: attemptIso,
      });
      return;
    }

    if (result.kind === "no_version") {
      await clearServerVersionMeta(db);
      return;
    }

    // result.kind === "unreadable": preserve cached version & observed_at, mark last attempt failed
    if (existing && existing.api_origin === apiOrigin) {
      await setServerVersionMeta(db, {
        ...existing,
        last_attempt_ok: false,
        last_attempt_at: attemptIso,
      });
    }
  });
}

export async function requestStoragePersistence(): Promise<StoragePersistenceStatus> {
  const storage = globalThis.navigator?.storage;
  if (!storage || typeof storage.persist !== "function") {
    return "unsupported";
  }
  try {
    if (typeof storage.persisted === "function") {
      const already = await storage.persisted();
      if (already) {
        return "granted";
      }
    }
    const granted = await storage.persist();
    return granted ? "granted" : "denied";
  } catch {
    return "denied";
  }
}

export interface StorageEstimateInfo {
  usageBytes: number | null;
  quotaBytes: number | null;
}

export async function getStorageEstimate(): Promise<StorageEstimateInfo> {
  const storage = globalThis.navigator?.storage;
  if (!storage || typeof storage.estimate !== "function") {
    return { usageBytes: null, quotaBytes: null };
  }
  try {
    const est = await storage.estimate();
    return {
      usageBytes: typeof est.usage === "number" ? est.usage : null,
      quotaBytes: typeof est.quota === "number" ? est.quota : null,
    };
  } catch {
    return { usageBytes: null, quotaBytes: null };
  }
}
