#!/usr/bin/env bash
# Read-only export of the data the digest experiments need, from the running
# production `db` container, into experiments/digest/data/ (git-ignored).
# Usage (from the repo root): experiments/digest/export_data.sh
set -euo pipefail
cd "$(dirname "$0")/../.."
OUT=experiments/digest/data
mkdir -p "$OUT"
FEEDS="${DIGEST_FEEDS:-'Last Week in AI','The Neuron','TLDR'}"

psql_json() {  # $1 = SQL returning one json value, $2 = output file
  docker compose exec -T db sh -c \
    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -qAt -v ON_ERROR_STOP=1 \
      -c "SET default_transaction_read_only = on;" -f -' <<<"$1" > "$2"
  echo "wrote $2 ($(wc -c < "$2") bytes)"
}

psql_json "
select coalesce(json_agg(t order by t.feed_title, t.published_at desc), '[]')
from (
  select i.id, f.title as feed_title, f.feed_url, i.title, i.canonical_url,
         i.published_at, i.fetched_at, i.raw_summary, i.extracted_text,
         i.extraction_status, i.extracted_links,
         e.tldr, e.takeaways, e.depth_type, e.relevance_tier,
         e.research_context, e.prompt_tokens
  from items i
  join feeds f on f.id = i.feed_id
  left join item_enrichments e on e.item_id = i.id and e.is_current
  where f.title in ($FEEDS)
) t;" "$OUT/digest_items.json"

psql_json "
select coalesce(json_agg(t), '[]')
from (
  select i.id, f.title as feed_title, i.title, i.canonical_url,
         i.published_at, i.fetched_at, i.cluster_id, e.model_name,
         e.embedding::text as embedding
  from item_embeddings e
  join items i on i.id = e.item_id
  join feeds f on f.id = i.feed_id
  where e.model_name = 'nomic-embed-text:latest'
) t;" "$OUT/embeddings.json"

psql_json "select coalesce(json_agg(t), '[]') from (select profile_markdown from interest_profiles where is_active) t;" "$OUT/interest_profile.json"

psql_json "
select coalesce(json_agg(t), '[]')
from (
  select i.id, f.title as feed_title, i.title, i.canonical_url, i.published_at,
         i.fetched_at, i.cluster_id, i.state
  from items i join feeds f on f.id = i.feed_id
) t;" "$OUT/all_items.json"
