#!/usr/bin/env bash
# Read-only export of podcast items (enclosures, show notes, current digest
# entries, enrichment) plus the active interest profile, from the running
# production `db` container into experiments/audio/data/ (git-ignored).
# Usage (from the repo root): experiments/audio/export_data.sh
set -euo pipefail
cd "$(dirname "$0")/../.."
OUT=experiments/audio/data
mkdir -p "$OUT"

psql_json() {  # $1 = SQL returning one json value, $2 = output file
  docker compose exec -T db sh -c \
    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -qAt -v ON_ERROR_STOP=1 \
      -c "SET default_transaction_read_only = on;" -f -' <<<"$1" > "$2"
  echo "wrote $2 ($(wc -c < "$2") bytes)"
}

psql_json "
select coalesce(json_agg(t order by t.feed_title, t.published_at desc), '[]')
from (
  select i.id, f.title as feed_title, f.content_kind, i.title, i.canonical_url,
         i.published_at, i.enclosure_url, i.enclosure_type,
         i.raw_summary, i.extracted_text,
         e.tldr, e.takeaways, e.relevance_tier, e.digest_entries
  from items i
  join feeds f on f.id = i.feed_id
  left join item_enrichments e on e.item_id = i.id and e.is_current
  where i.enclosure_url is not null
) t;" "$OUT/podcast_items.json"

psql_json "select coalesce(json_agg(t), '[]') from (select profile_markdown from interest_profiles where is_active) t;" "$OUT/interest_profile.json"
