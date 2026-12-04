/**
 * Detached local search engine backed by MiniSearch (1c §8.2, 1c-D04, U-20).
 *
 * Hydrates from Dexie `items` and updates incrementally on bootstrap/pull/eviction.
 * Produces structured XSS-safe `SnippetFragmentDTO[][]` matching `GET /api/v1/search`.
 *
 * Note (U-20): Phase 1 MiniSearch uses prefix + exact token matching without English
 * stemming, so inflected forms (e.g. "running" vs "run") may differ slightly from
 * PostgreSQL's `english` FTS dictionary.
 */

import MiniSearch from "minisearch";
import type { LocalItemRecord } from "../db/schema";
import { isItemEnriched } from "../reader/clusterGrouping";
import type {
  SearchItemDTO,
  SearchResponse,
  SearchResultDTO,
  SnippetFragmentDTO,
} from "../types/api";
import { parseSearchQuery } from "./queryParser";

export const MAX_CLIENT_SEARCH_TRANSCRIPT_CHARS = 100_000;

interface IndexedDoc {
  id: string;
  title: string;
  tags_text: string;
  tldr: string;
  research_context: string;
  digest_text: string;
  author: string;
  takeaways_text: string;
  research_source_titles: string;
  lead_excerpt: string;
  transcript_text: string;
}

export interface LocalSearchFilters {
  q?: string | null;
  feed_id?: string | null;
  category_id?: string | null;
  feedCategoryMap?: Map<string, string | null>;
  state?: "unread" | "read" | "expired" | null;
  is_starred?: boolean | null;
  tag?: string | null;
  depth?: string | null;
  min_tier?: number | null;
  has_transcript?: boolean | null;
  date_from?: string | null;
  date_to?: string | null;
  sort?: "relevance" | "newest";
  limit?: number;
  offset?: number;
}

function buildDigestText(item: LocalItemRecord): string {
  const entries = item.enrichment?.digest_entries;
  if (!entries || entries.length === 0) return "";
  const parts: string[] = [];
  for (const entry of entries) {
    if (entry.sponsored) continue;
    if (entry.headline) parts.push(entry.headline);
    const body = entry.gist || entry.source_excerpt;
    if (body) parts.push(body);
    if (entry.research_context) parts.push(entry.research_context);
  }
  return parts.join(" ");
}

function collectResearchSourceTitles(item: LocalItemRecord): string {
  const titles: string[] = [];
  for (const s of item.research_sources ?? []) {
    if (s.title) titles.push(s.title);
  }
  for (const entry of item.enrichment?.digest_entries ?? []) {
    if (entry.sponsored) continue;
    for (const s of entry.research_sources ?? []) {
      if (s.title) titles.push(s.title);
    }
  }
  return titles.join(" ");
}

function capTranscriptText(raw: string | undefined | null): string {
  if (!raw) return "";
  return raw.length > MAX_CLIENT_SEARCH_TRANSCRIPT_CHARS
    ? raw.slice(0, MAX_CLIENT_SEARCH_TRANSCRIPT_CHARS)
    : raw;
}

function toIndexedDoc(item: LocalItemRecord, transcriptText = ""): IndexedDoc {
  const enriched = isItemEnriched(item);
  return {
    id: item.id,
    title: item.title,
    tags_text: (item.tags ?? []).join(" "),
    tldr: enriched ? (item.enrichment?.tldr ?? "") : "",
    research_context: enriched ? (item.enrichment?.research_context ?? "") : "",
    digest_text: enriched ? buildDigestText(item) : "",
    author: item.author ?? "",
    takeaways_text: enriched ? (item.enrichment?.takeaways ?? []).join(" ") : "",
    research_source_titles: collectResearchSourceTitles(item),
    lead_excerpt: item.lead_excerpt ?? "",
    transcript_text: capTranscriptText(transcriptText),
  };
}

function toSearchItemDTO(item: LocalItemRecord): SearchItemDTO {
  return {
    id: item.id,
    feed_id: item.feed_id,
    cluster_id: item.cluster_id,
    raw_url: item.raw_url,
    canonical_url: item.canonical_url,
    title: item.title,
    author: item.author,
    published_at: item.published_at,
    fetched_at: item.fetched_at,
    lead_excerpt: item.lead_excerpt,
    extraction_status: item.extraction_status,
    enclosure_url: item.enclosure_url ?? null,
    enclosure_type: item.enclosure_type ?? null,
    state: item.state,
    is_starred: item.is_starred,
    read_at: item.read_at,
    starred_at: item.starred_at,
    expired_at: item.expired_at,
    unexpired_at: item.unexpired_at,
    read_state_updated_at: item.read_state_updated_at,
    starred_updated_at: item.starred_updated_at,
    ingest_sync_seq: item.ingest_sync_seq,
    enrichment: item.enrichment,
    tags: item.tags,
    research_sources: item.research_sources,
    user_feedback: item.user_feedback,
    transcript: item.transcript ?? null,
    updated_at: item.updated_at,
  };
}

function escapeRegExp(literal: string): string {
  return literal.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Extract up to 2 context windows (~160 chars) around matched terms/phrases as pure
 * structured `SnippetFragmentDTO[][]` — zero HTML emitted, safe for `<script>` payloads.
 */
export function buildSafeSnippets(
  text: string,
  highlights: readonly string[],
  maxFragments = 2,
  windowChars = 160,
): SnippetFragmentDTO[][] {
  const clean = text.replace(/\s+/g, " ").trim();
  if (!clean || highlights.length === 0) {
    return [];
  }

  const ordered = Array.from(new Set(highlights.filter((h) => h.length > 0))).sort(
    (a, b) => b.length - a.length,
  );
  if (ordered.length === 0) {
    return [];
  }

  const pattern = new RegExp(`(${ordered.map(escapeRegExp).join("|")})`, "gi");
  const matches: Array<{ start: number; end: number }> = [];
  let m: RegExpExecArray | null;
  while ((m = pattern.exec(clean)) !== null) {
    matches.push({ start: m.index, end: m.index + m[0].length });
    if (matches.length >= 20) break;
  }

  if (matches.length === 0) {
    return [];
  }

  const windows: Array<{ start: number; end: number }> = [];
  for (const hit of matches) {
    if (windows.length >= maxFragments) break;
    const half = Math.floor(windowChars / 2);
    const start = Math.max(0, hit.start - half);
    const end = Math.min(clean.length, Math.max(hit.end + half, start + windowChars));
    const overlaps = windows.some((w) => start <= w.end && end >= w.start);
    if (!overlaps) {
      windows.push({ start, end });
    }
  }

  return windows.map((win) => {
    const slice = clean.slice(win.start, win.end);
    const frags: SnippetFragmentDTO[] = [];
    const subPattern = new RegExp(`(${ordered.map(escapeRegExp).join("|")})`, "gi");
    let cursor = 0;
    let sub: RegExpExecArray | null;
    while ((sub = subPattern.exec(slice)) !== null) {
      if (sub.index > cursor) {
        frags.push({ text: slice.slice(cursor, sub.index), highlight: false });
      }
      frags.push({ text: sub[0], highlight: true });
      cursor = sub.index + sub[0].length;
    }
    if (cursor < slice.length) {
      frags.push({ text: slice.slice(cursor), highlight: false });
    }
    return frags;
  });
}

function itemMatchesFacets(item: LocalItemRecord, filters: LocalSearchFilters): boolean {
  if (filters.feed_id && item.feed_id !== filters.feed_id.toLowerCase()) {
    return false;
  }
  if (filters.category_id && filters.feedCategoryMap) {
    const itemCat = filters.feedCategoryMap.get(item.feed_id) ?? null;
    if (itemCat !== filters.category_id.toLowerCase()) {
      return false;
    }
  }
  if (filters.state && item.state !== filters.state) {
    return false;
  }
  if (filters.is_starred !== undefined && filters.is_starred !== null) {
    if (item.is_starred !== filters.is_starred) {
      return false;
    }
  }
  if (filters.tag && filters.tag.trim()) {
    const wanted = filters.tag.trim().toLowerCase();
    if (!(item.tags ?? []).some((t) => t.toLowerCase() === wanted)) {
      return false;
    }
  }
  const hasValidEnrichment = isItemEnriched(item);
  if (filters.depth && filters.depth.trim()) {
    if (!hasValidEnrichment || item.enrichment?.depth_type !== filters.depth) {
      return false;
    }
  }
  if (filters.min_tier !== undefined && filters.min_tier !== null) {
    const tier = hasValidEnrichment ? (item.enrichment?.relevance_tier ?? 0) : 0;
    if (tier < filters.min_tier) {
      return false;
    }
  }
  if (filters.has_transcript !== undefined && filters.has_transcript !== null) {
    const hasTr = Boolean(item.transcript?.has_transcript);
    if (hasTr !== filters.has_transcript) {
      return false;
    }
  }
  if (filters.date_from && item.effective_date < filters.date_from) {
    return false;
  }
  if (filters.date_to && item.effective_date > filters.date_to) {
    return false;
  }
  return true;
}

function combinedSearchableLower(item: LocalItemRecord, transcriptText = ""): string {
  const enriched = isItemEnriched(item);
  return [
    item.title,
    item.author ?? "",
    (item.tags ?? []).join(" "),
    enriched ? (item.enrichment?.tldr ?? "") : "",
    enriched ? (item.enrichment?.research_context ?? "") : "",
    enriched ? buildDigestText(item) : "",
    enriched ? (item.enrichment?.takeaways ?? []).join(" ") : "",
    collectResearchSourceTitles(item),
    item.lead_excerpt ?? "",
    transcriptText,
  ]
    .join(" ")
    .replace(/\s+/g, " ")
    .toLowerCase();
}

export class LocalSearchIndex {
  private mini: MiniSearch<IndexedDoc>;
  private itemsById = new Map<string, LocalItemRecord>();
  private transcriptsById = new Map<string, string>();

  constructor() {
    this.mini = this.createMiniSearch();
  }

  private createMiniSearch(): MiniSearch<IndexedDoc> {
    return new MiniSearch<IndexedDoc>({
      fields: [
        "title",
        "tags_text",
        "tldr",
        "research_context",
        "digest_text",
        "author",
        "takeaways_text",
        "research_source_titles",
        "lead_excerpt",
        "transcript_text",
      ],
      storeFields: [],
      searchOptions: {
        boost: {
          title: 4.0,
          tags_text: 3.0,
          tldr: 3.0,
          research_context: 2.0,
          digest_text: 2.0,
          author: 2.0,
          takeaways_text: 1.5,
          research_source_titles: 1.5,
          lead_excerpt: 1.0,
          transcript_text: 0.8,
        },
        prefix: true,
        combineWith: "AND",
      },
    });
  }

  get size(): number {
    return this.itemsById.size;
  }

  get cachedTranscriptCount(): number {
    return this.transcriptsById.size;
  }

  rebuild(items: readonly LocalItemRecord[], transcriptTexts?: ReadonlyMap<string, string>): void {
    this.mini = this.createMiniSearch();
    this.itemsById.clear();
    this.transcriptsById.clear();
    const docs: IndexedDoc[] = [];
    for (const item of items) {
      this.itemsById.set(item.id, item);
      const rawTr = transcriptTexts?.get(item.id);
      const capped = capTranscriptText(rawTr);
      if (capped) {
        this.transcriptsById.set(item.id, capped);
      }
      docs.push(toIndexedDoc(item, capped));
    }
    if (docs.length > 0) {
      this.mini.addAll(docs);
    }
  }

  upsert(item: LocalItemRecord, transcriptText?: string): void {
    let tr = this.transcriptsById.get(item.id) ?? "";
    if (transcriptText !== undefined) {
      tr = capTranscriptText(transcriptText);
      if (tr) {
        this.transcriptsById.set(item.id, tr);
      } else {
        this.transcriptsById.delete(item.id);
      }
    }
    const doc = toIndexedDoc(item, tr);
    if (this.itemsById.has(item.id)) {
      this.mini.replace(doc);
    } else {
      this.mini.add(doc);
    }
    this.itemsById.set(item.id, item);
  }

  setTranscriptText(itemId: string, plainText: string | null): void {
    const id = itemId.toLowerCase();
    const capped = capTranscriptText(plainText);
    if (capped) {
      this.transcriptsById.set(id, capped);
    } else {
      this.transcriptsById.delete(id);
    }
    const item = this.itemsById.get(id);
    if (item) {
      this.mini.replace(toIndexedDoc(item, capped));
    }
  }

  discard(itemId: string): void {
    const id = itemId.toLowerCase();
    this.transcriptsById.delete(id);
    if (this.itemsById.has(id)) {
      this.mini.discard(id);
      this.itemsById.delete(id);
    }
  }

  search(filters: LocalSearchFilters): SearchResponse {
    const parsed = parseSearchQuery(filters.q);
    const limit = Math.min(100, Math.max(1, filters.limit ?? 20));
    const offset = Math.max(0, filters.offset ?? 0);
    const requestedSort = filters.sort ?? "relevance";
    const effectiveSort: "relevance" | "newest" = parsed.isEmpty ? "newest" : requestedSort;

    const candidates: Array<{ item: LocalItemRecord; score: number | null }> = [];

    if (parsed.isEmpty) {
      // Check if raw query had only punctuation/stop noise vs blank
      if (parsed.raw.length > 0) {
        return {
          query: parsed.raw,
          sort: effectiveSort,
          total: 0,
          limit,
          offset,
          results: [],
        };
      }
      for (const item of this.itemsById.values()) {
        if (itemMatchesFacets(item, filters)) {
          candidates.push({ item, score: null });
        }
      }
    } else {
      const miniQuery = [...parsed.positiveTerms, ...parsed.positivePhrases].join(" ");
      const hits = this.mini.search(miniQuery);
      for (const hit of hits) {
        const item = this.itemsById.get(String(hit.id));
        if (!item || !itemMatchesFacets(item, filters)) {
          continue;
        }
        const hay = combinedSearchableLower(item, this.transcriptsById.get(item.id) ?? "");
        if (parsed.positivePhrases.some((p) => !hay.includes(p))) {
          continue;
        }
        if (parsed.excludedPhrases.some((p) => hay.includes(p))) {
          continue;
        }
        if (parsed.excludedTerms.some((t) => hay.includes(t))) {
          continue;
        }
        candidates.push({ item, score: hit.score });
      }
    }

    candidates.sort((a, b) => {
      if (effectiveSort === "relevance" && a.score !== null && b.score !== null) {
        if (b.score !== a.score) {
          return b.score - a.score;
        }
      }
      if (b.item.effective_date !== a.item.effective_date) {
        return b.item.effective_date > a.item.effective_date ? 1 : -1;
      }
      return b.item.id > a.item.id ? 1 : b.item.id < a.item.id ? -1 : 0;
    });

    const total = candidates.length;
    const pageSlice = candidates.slice(offset, offset + limit);
    const highlightTerms = [...parsed.positivePhrases, ...parsed.positiveTerms];

    const results: SearchResultDTO[] = pageSlice.map(({ item, score }) => {
      let snippet: SnippetFragmentDTO[][] = [];
      if (!parsed.isEmpty) {
        const snippetCandidates = [
          isItemEnriched(item) ? buildDigestText(item) : null,
          item.lead_excerpt,
          isItemEnriched(item) ? item.enrichment?.research_context : null,
          isItemEnriched(item) ? item.enrichment?.tldr : null,
          collectResearchSourceTitles(item),
          item.title,
          this.transcriptsById.get(item.id) ?? null,
        ];
        for (const candidate of snippetCandidates) {
          if (!candidate) continue;
          const built = buildSafeSnippets(candidate, highlightTerms);
          if (built.length > 0) {
            snippet = built;
            break;
          }
        }
      }
      return {
        item: toSearchItemDTO(item),
        rank: score,
        snippet,
      };
    });

    return {
      query: parsed.raw || null,
      sort: effectiveSort,
      total,
      limit,
      offset,
      results,
    };
  }
}
