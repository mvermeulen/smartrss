#!/usr/bin/env bash
set -euo pipefail

# SmartRSS automated restore drill (NFR-OPS-01, Y-08)
# Restores latest (or newly taken) dump into a temporary database, rotates
# instance_epoch strictly against the drill DB (passing URL via env var, I-18),
# verifies production is untouched, verifies Alembic head, durable 1a-1e table
# row counts, and pgvector usability, and drops the temporary DB.

if [[ "${DRILL_SKIP_DOTENV:-0}" != "1" && -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

DB_SERVICE="${DRILL_DB_SERVICE:-db}"
POSTGRES_USER="${POSTGRES_USER:-smartrss}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-smartrss}"
POSTGRES_DB="${POSTGRES_DB:-smartrss}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
DRILL_DB="${DRILL_DB_NAME:-smartrss_restore_drill}"
DUMP_FILE="${1:-}"
FRESH_DUMP=0

COMPOSE_CMD=(docker compose)
if [[ -n "${DRILL_COMPOSE_PROFILE:-}" ]]; then
  COMPOSE_CMD+=(--profile "$DRILL_COMPOSE_PROFILE")
fi

# Single authoritative list of durable tables whose loss would lose data (1a-1e, Y-08).
# Excludes volatile worker tables (jobs, stage_metrics, pipeline_runs) that mutate concurrently.
DRILL_TABLES=(
  categories
  feeds
  items
  devices
  clusters
  cluster_exclusions
  item_embeddings
  item_enrichments
  item_tags
  item_transcripts
  research_sources
  feedback_events
  tags
  interest_profiles
  prompt_configs
  llm_config_audit
  model_ab_trials
  model_comparison_votes
  sync_changes
)

build_counts_sql() {
  local parts=()
  local tbl
  for tbl in "${DRILL_TABLES[@]}"; do
    parts+=("SELECT '${tbl}=' || (SELECT count(*) FROM ${tbl})")
  done
  local IFS=$'\n'
  local joined=""
  local i
  for ((i = 0; i < ${#parts[@]}; i++)); do
    if [[ $i -gt 0 ]]; then
      joined+=" UNION ALL "
    fi
    joined+="${parts[$i]}"
  done
  printf '%s;' "$joined"
}

COUNTS_SQL="$(build_counts_sql)"

if [[ -z "$DUMP_FILE" ]]; then
  DUMP_FILE="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'smartrss-*.dump' -size +0c 2>/dev/null | sort | tail -n 1 || true)"
fi

if [[ -z "$DUMP_FILE" || ! -s "$DUMP_FILE" ]]; then
  echo "[restore-drill] No existing dump found; creating a fresh backup first..."
  BACKUP_DB_SERVICE="$DB_SERVICE" ./scripts/backup.sh
  DUMP_FILE="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'smartrss-*.dump' -size +0c | sort | tail -n 1)"
  FRESH_DUMP=1
fi

echo "[restore-drill] Using dump: ${DUMP_FILE}"

cleanup() {
  echo "[restore-drill] Dropping temporary database '${DRILL_DB}'..."
  "${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
    psql -U "$POSTGRES_USER" -d postgres -v ON_ERROR_STOP=1 \
    -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${DRILL_DB}' AND pid <> pg_backend_pid();" \
    > /dev/null 2>&1 || true
  "${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
    dropdb -U "$POSTGRES_USER" --if-exists "$DRILL_DB" > /dev/null 2>&1 || true
}
trap cleanup EXIT

# Record production instance_epoch and counts before drill
PROD_EPOCH_BEFORE="$("${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT instance_epoch FROM sync_state WHERE id = 1;")"
PROD_COUNTS="$("${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "$COUNTS_SQL")"

echo "[restore-drill] Creating fresh drill database '${DRILL_DB}'..."
"${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" dropdb -U "$POSTGRES_USER" --if-exists "$DRILL_DB"
"${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" createdb -U "$POSTGRES_USER" "$DRILL_DB"

echo "[restore-drill] Restoring archive into '${DRILL_DB}'..."
"${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
  pg_restore -U "$POSTGRES_USER" -d "$DRILL_DB" --no-owner --clean --if-exists < "$DUMP_FILE"

OLD_EPOCH="$("${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
  psql -U "$POSTGRES_USER" -d "$DRILL_DB" -tAc "SELECT instance_epoch FROM sync_state WHERE id = 1;")"

if [[ -z "$OLD_EPOCH" ]]; then
  echo "[restore-drill] ERROR: sync_state.instance_epoch missing in drill DB." >&2
  exit 1
fi

echo "[restore-drill] Drill DB old instance_epoch: ${OLD_EPOCH}"

# Build explicit drill DATABASE_URL and pass strictly via env var (not CLI argv, I-18)
if [[ -n "${DRILL_DATABASE_URL:-}" ]]; then
  TARGET_URL="$DRILL_DATABASE_URL"
else
  TARGET_URL="postgresql+psycopg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@${DB_SERVICE}:5432/${DRILL_DB}"
fi

# Export the URL into this shell's environment only; never interpolate it into any argv
# (`-e NAME` without `=value` makes docker compose forward it from the environment, so the
# password never appears in `ps` output for the docker CLI process).
export SMARTRSS_DRILL_DATABASE_URL="$TARGET_URL"
unset TARGET_URL

if [[ "${DRILL_USE_LOCAL_CLI:-0}" == "1" ]]; then
  uv run --directory backend smartrss db rotate-epoch --database-url-env SMARTRSS_DRILL_DATABASE_URL
  EXPECTED_HEAD="$(uv run --directory backend alembic heads | awk '{print $1}' | head -n 1)"
else
  "${COMPOSE_CMD[@]}" run --rm --no-deps \
    -e SMARTRSS_DRILL_DATABASE_URL \
    api smartrss db rotate-epoch --database-url-env SMARTRSS_DRILL_DATABASE_URL
  EXPECTED_HEAD="$("${COMPOSE_CMD[@]}" run --rm --no-deps api alembic heads | awk '{print $1}' | head -n 1)"
fi

NEW_EPOCH="$("${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
  psql -U "$POSTGRES_USER" -d "$DRILL_DB" -tAc "SELECT instance_epoch FROM sync_state WHERE id = 1;")"

echo "[restore-drill] Drill DB new instance_epoch: ${NEW_EPOCH}"

if [[ "$NEW_EPOCH" == "$OLD_EPOCH" || -z "$NEW_EPOCH" ]]; then
  echo "[restore-drill] ERROR: instance_epoch did not rotate!" >&2
  exit 1
fi

PROD_EPOCH_AFTER="$("${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT instance_epoch FROM sync_state WHERE id = 1;")"

if [[ "$PROD_EPOCH_BEFORE" != "$PROD_EPOCH_AFTER" ]]; then
  echo "[restore-drill] ERROR: Production instance_epoch changed during drill!" >&2
  exit 1
fi

DRILL_HEAD="$("${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
  psql -U "$POSTGRES_USER" -d "$DRILL_DB" -tAc "SELECT version_num FROM alembic_version;")"

if [[ "$DRILL_HEAD" != "$EXPECTED_HEAD" ]]; then
  echo "[restore-drill] ERROR: Alembic head mismatch (drill=${DRILL_HEAD}, expected=${EXPECTED_HEAD})." >&2
  exit 1
fi

DRILL_COUNTS="$("${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
  psql -U "$POSTGRES_USER" -d "$DRILL_DB" -tAc "$COUNTS_SQL")"

if [[ -z "$DRILL_COUNTS" ]]; then
  echo "[restore-drill] ERROR: Failed to query expected table row counts in drill DB." >&2
  exit 1
fi

PROD_COUNTS_INLINE="$(printf '%s\n' "$PROD_COUNTS" | tr '\n' ' ' | sed 's/ $//')"
DRILL_COUNTS_INLINE="$(printf '%s\n' "$DRILL_COUNTS" | tr '\n' ' ' | sed 's/ $//')"

if [[ "$FRESH_DUMP" -eq 1 && "$DRILL_COUNTS" != "$PROD_COUNTS" ]]; then
  echo "[restore-drill] ERROR: Row count mismatch (drill='${DRILL_COUNTS_INLINE}' vs source='${PROD_COUNTS_INLINE}')." >&2
  exit 1
fi

# Verify every table that is non-empty in production restored with >0 rows in the drill DB (Y-08)
declare -A PROD_MAP=()
declare -A DRILL_MAP=()
while IFS='=' read -r tbl cnt; do
  [[ -n "$tbl" ]] && PROD_MAP["$tbl"]="$cnt"
done <<< "$PROD_COUNTS"
while IFS='=' read -r tbl cnt; do
  [[ -n "$tbl" ]] && DRILL_MAP["$tbl"]="$cnt"
done <<< "$DRILL_COUNTS"

for tbl in "${DRILL_TABLES[@]}"; do
  p_cnt="${PROD_MAP[$tbl]:-0}"
  d_cnt="${DRILL_MAP[$tbl]:-0}"
  if [[ "$p_cnt" -gt 0 && "$d_cnt" -eq 0 ]]; then
    echo "[restore-drill] ERROR: Table '${tbl}' has ${p_cnt} row(s) in source DB but restored empty in drill DB!" >&2
    exit 1
  fi
done

# Verify pgvector extension & embedding usability when item_embeddings is non-empty (Y-08)
DRILL_EMBED_COUNT="${DRILL_MAP[item_embeddings]:-0}"
if [[ "$DRILL_EMBED_COUNT" -gt 0 ]]; then
  BAD_DIMS="$("${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
    psql -U "$POSTGRES_USER" -d "$DRILL_DB" -v ON_ERROR_STOP=1 -tAc \
    "SELECT count(*) FROM item_embeddings WHERE vector_dims(embedding) IS NULL OR vector_dims(embedding) <= 0 OR vector_dims(embedding) <> dimensions;")"
  if [[ "${BAD_DIMS:-1}" -ne 0 ]]; then
    echo "[restore-drill] ERROR: ${BAD_DIMS} restored item_embeddings row(s) have invalid or mismatched vector_dims!" >&2
    exit 1
  fi
  KNN_HIT="$("${COMPOSE_CMD[@]}" exec -T "$DB_SERVICE" \
    psql -U "$POSTGRES_USER" -d "$DRILL_DB" -v ON_ERROR_STOP=1 -tAc \
    "SELECT item_id FROM item_embeddings ORDER BY embedding <=> (SELECT embedding FROM item_embeddings ORDER BY item_id ASC LIMIT 1) LIMIT 1;")"
  if [[ -z "$KNN_HIT" ]]; then
    echo "[restore-drill] ERROR: pgvector cosine (<=>) query returned no rows on non-empty item_embeddings!" >&2
    exit 1
  fi
fi

echo "[restore-drill] Verified Alembic head (${DRILL_HEAD}), epoch rotation, untouched production DB, pgvector usability, and row counts: ${DRILL_COUNTS_INLINE} (source: ${PROD_COUNTS_INLINE})"
echo "[restore-drill] PASS"
