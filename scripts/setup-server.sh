#!/usr/bin/env bash
# SmartRSS guided, idempotent first-time server setup (NFR-OPS-02, E-09, 1d-ops §4).
# Safe to re-run: never overwrites an existing .env and never runs sudo automatically.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RENDER_HELPER="$REPO_ROOT/scripts/_render_env.py"

NON_INTERACTIVE=0
WORKER_MODE=""
EXPLICIT_WORKER_MODE=0
LAN_PORT="8080"
EXPLICIT_LAN_PORT=0
SSRF_BLOCKED_CIDRS=""
EXPLICIT_SSRF_CIDRS=0
GPU_BUDGET_GIB=""
EXPLICIT_GPU_BUDGET=0
OPML_FILE=""
DEVICE_NAME="Primary Laptop"
DEVICE_PLATFORM="ubuntu"
INSTALL_WORKER_TIMER=""
INSTALL_WHISPER_SERVICE=0
SKIP_PAIR=0
RECOVER_ENV=0
ENV_FILE="$REPO_ROOT/.env"
LAN_HOSTS=()

usage() {
  cat <<'EOF'
Usage: scripts/setup-server.sh [OPTIONS]

Guided, idempotent SmartRSS server setup (safe to re-run; never overwrites .env or runs sudo).

Options:
  --non-interactive              Use defaults/flags without prompting
  --worker-mode <daemon|cron>    Worker execution mode (default: daemon)
  --lan-host <host-or-ip>        LAN hostname or IPv4 (repeatable or comma-separated)
  --lan-port <1..65535>          LAN web entry port (default: 8080)
  --ssrf-blocked-cidrs <cidrs>   Optional comma-separated extra blocked CIDRs (e.g. WAN /32)
  --gpu-budget-gib <float>       Optional host GPU memory budget in GiB (4..512) for model preset
  --opml <path>                  Optional host OPML file to import after migration
  --device-name <name>           Device name for initial pairing code (default: "Primary Laptop")
  --device-platform <p>          ubuntu | android | web (default: ubuntu)
  --install-worker-timer         Install/enable systemd user timer in cron mode
  --no-worker-timer              Skip systemd user timer installation in cron mode
  --install-whisper-service      Install/enable host systemd user unit for whisper-server
  --skip-pair                    Skip generating a pairing code
  --recover-env                  Recover a missing .env (mode 0600) from existing project containers
  --env-file <path>              Target .env path (default: <repo>/.env)
  -h, --help                     Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --non-interactive)
      NON_INTERACTIVE=1
      shift
      ;;
    --worker-mode)
      [[ $# -ge 2 ]] || { echo "ERROR: --worker-mode requires daemon or cron" >&2; exit 2; }
      WORKER_MODE="$2"
      EXPLICIT_WORKER_MODE=1
      shift 2
      ;;
    --lan-host)
      [[ $# -ge 2 ]] || { echo "ERROR: --lan-host requires a hostname or IPv4" >&2; exit 2; }
      LAN_HOSTS+=("$2")
      shift 2
      ;;
    --lan-port)
      [[ $# -ge 2 ]] || { echo "ERROR: --lan-port requires a port number" >&2; exit 2; }
      LAN_PORT="$2"
      EXPLICIT_LAN_PORT=1
      shift 2
      ;;
    --ssrf-blocked-cidrs)
      [[ $# -ge 2 ]] || { echo "ERROR: --ssrf-blocked-cidrs requires a value" >&2; exit 2; }
      SSRF_BLOCKED_CIDRS="$2"
      EXPLICIT_SSRF_CIDRS=1
      shift 2
      ;;
    --gpu-budget-gib)
      [[ $# -ge 2 ]] || { echo "ERROR: --gpu-budget-gib requires a number in GiB (4..512)" >&2; exit 2; }
      GPU_BUDGET_GIB="$2"
      EXPLICIT_GPU_BUDGET=1
      shift 2
      ;;
    --opml)
      [[ $# -ge 2 ]] || { echo "ERROR: --opml requires a file path" >&2; exit 2; }
      OPML_FILE="$2"
      shift 2
      ;;
    --device-name)
      [[ $# -ge 2 ]] || { echo "ERROR: --device-name requires a value" >&2; exit 2; }
      DEVICE_NAME="$2"
      shift 2
      ;;
    --device-platform)
      [[ $# -ge 2 ]] || { echo "ERROR: --device-platform requires ubuntu|android|web" >&2; exit 2; }
      DEVICE_PLATFORM="$2"
      shift 2
      ;;
    --install-worker-timer)
      INSTALL_WORKER_TIMER="yes"
      shift
      ;;
    --no-worker-timer)
      INSTALL_WORKER_TIMER="no"
      shift
      ;;
    --install-whisper-service)
      INSTALL_WHISPER_SERVICE=1
      shift
      ;;
    --skip-pair)
      SKIP_PAIR=1
      shift
      ;;
    --recover-env)
      RECOVER_ENV=1
      shift
      ;;
    --env-file)
      [[ $# -ge 2 ]] || { echo "ERROR: --env-file requires a path" >&2; exit 2; }
      ENV_FILE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

# 1. Fail-fast argument validation (before touching disk or Docker)
if [[ -n "$WORKER_MODE" && "$WORKER_MODE" != "daemon" && "$WORKER_MODE" != "cron" ]]; then
  echo "ERROR: --worker-mode must be 'daemon' or 'cron' (got '$WORKER_MODE')" >&2
  exit 2
fi
if ! [[ "$LAN_PORT" =~ ^[0-9]+$ ]] || (( LAN_PORT < 1 || LAN_PORT > 65535 )); then
  echo "ERROR: --lan-port must be an integer between 1 and 65535 (got '$LAN_PORT')" >&2
  exit 2
fi
if [[ "$DEVICE_PLATFORM" != "ubuntu" && "$DEVICE_PLATFORM" != "android" && "$DEVICE_PLATFORM" != "web" ]]; then
  echo "ERROR: --device-platform must be ubuntu, android, or web (got '$DEVICE_PLATFORM')" >&2
  exit 2
fi
if [[ -n "$OPML_FILE" ]]; then
  if [[ ! -f "$OPML_FILE" || ! -r "$OPML_FILE" ]]; then
    echo "ERROR: --opml file is missing or unreadable: $OPML_FILE" >&2
    exit 2
  fi
  opml_bytes="$(wc -c < "$OPML_FILE")"
  if (( opml_bytes > 2097152 )); then
    echo "ERROR: --opml file exceeds 2 MiB limit ($opml_bytes bytes): $OPML_FILE" >&2
    exit 2
  fi
fi

# Validate LAN hosts and SSRF CIDRs upfront on EVERY run before touching disk or Docker (G-01)
if command -v python3 >/dev/null 2>&1; then
  val_args=(
    "$RENDER_HELPER" validate
    --lan-port "$LAN_PORT"
    --worker-mode "$WORKER_MODE"
    --ssrf-blocked-cidrs "$SSRF_BLOCKED_CIDRS"
  )
  if [[ "$EXPLICIT_GPU_BUDGET" -eq 1 ]]; then
    val_args+=(--gpu-budget-gib "$GPU_BUDGET_GIB")
  fi
  for h in "${LAN_HOSTS[@]}"; do
    val_args+=(--lan-host "$h")
  done
  python3 "${val_args[@]}"
fi

# 2. Prerequisite checks (never runs sudo)
"$REPO_ROOT/scripts/check-prereqs.sh" --mode server
if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: Missing required command 'python3'. Install: sudo apt install python3" >&2
  exit 1
fi

# 2b. Optional .env recovery from existing Compose containers (DP-04)
if [[ "$RECOVER_ENV" -eq 1 ]]; then
  rec_json="$(
    python3 "$RENDER_HELPER" recover \
      --template "$REPO_ROOT/.env.example" \
      --output "$ENV_FILE" \
      --repo-root "$REPO_ROOT"
  )"
  python3 - "$rec_json" <<'PY'
import json, sys
meta = json.loads(sys.argv[1])
svcs = ", ".join(meta.get("recovered_services") or [])
verified = ", ".join(meta.get("verified_services") or [])
count = meta.get("recovered_key_count", 0)
mode = meta.get("mode_octal", "0600")
out = meta.get("output", ".env")
defaulted = meta.get("defaulted_keys") or []
print(f"[setup] Recovered mode-{mode} {out} from existing container(s): {svcs} ({count} settings).")
if verified:
    print(f"[setup] Verified resolved environment via 'docker compose config' for: {verified}.")
print(
    "[setup] Note: Recovered .env pins every setting to the containers' current effective values "
    "(including keys that previously relied on Compose defaults)."
)
if defaulted:
    print(
        "[setup] Note: Keys not present in containers were left at .env.example defaults: "
        + ", ".join(defaulted)
    )
print("[setup] Next: run 'make doctor' to inspect deployment status, then 'make backup && make up'.")
PY
  exit 0
fi

detect_primary_ipv4() {
  local ip_out=""
  if command -v ip >/dev/null 2>&1; then
    ip_out="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}' || true)"
  fi
  if [[ -z "$ip_out" ]] && command -v hostname >/dev/null 2>&1; then
    ip_out="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  fi
  if [[ "$ip_out" == 127.* ]]; then
    ip_out=""
  fi
  echo "$ip_out"
}

detect_mdns_host() {
  local short_host=""
  if command -v hostname >/dev/null 2>&1; then
    short_host="$(hostname -s 2>/dev/null || true)"
  fi
  if [[ -n "$short_host" && "$short_host" != "localhost" ]] && command -v getent >/dev/null 2>&1; then
    if getent hosts "${short_host}.local" >/dev/null 2>&1; then
      echo "${short_host}.local"
      return 0
    fi
  fi
  echo ""
}

# 3. Atomically non-destructive .env creation / inspection
PRIMARY_LAN_HOST="localhost"
EFFECTIVE_PORT="$LAN_PORT"
EFFECTIVE_WORKER_MODE="${WORKER_MODE:-daemon}"

inspect_existing_env() {
  local meta_json
  meta_json="$(python3 "$RENDER_HELPER" inspect --env-file "$ENV_FILE")"
  PRIMARY_LAN_HOST="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["primary_lan_host"])' "$meta_json")"
  EFFECTIVE_PORT="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["lan_port"])' "$meta_json")"
  EFFECTIVE_WORKER_MODE="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["worker_mode"])' "$meta_json")"
  local insecure placeholder mode_octal
  insecure="$(python3 -c 'import json,sys; print("1" if json.loads(sys.argv[1])["insecure_permissions"] else "0")' "$meta_json")"
  placeholder="$(python3 -c 'import json,sys; print("1" if json.loads(sys.argv[1])["placeholder_password"] else "0")' "$meta_json")"
  mode_octal="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["mode_octal"])' "$meta_json")"
  echo "[setup] Preserved existing ${ENV_FILE} (edit it manually to reconfigure)."
  if [[ "$insecure" == "1" ]]; then
    echo "[setup] WARNING: ${ENV_FILE} has permissions ${mode_octal}; restrict it with: chmod 600 ${ENV_FILE}" >&2
  fi
  if [[ "$placeholder" == "1" ]]; then
    echo "[setup] WARNING: ${ENV_FILE} still uses the default placeholder POSTGRES_PASSWORD!" >&2
  fi

  # Check explicitly passed flags against preserved .env values (G-01)
  local conflict_args=("$RENDER_HELPER" check-conflicts --env-file "$ENV_FILE")
  if [[ "$EXPLICIT_WORKER_MODE" -eq 1 ]]; then
    conflict_args+=(--worker-mode "$WORKER_MODE")
  fi
  if [[ "$EXPLICIT_LAN_PORT" -eq 1 ]]; then
    conflict_args+=(--lan-port "$LAN_PORT")
  fi
  if [[ "$EXPLICIT_SSRF_CIDRS" -eq 1 ]]; then
    conflict_args+=(--ssrf-blocked-cidrs "$SSRF_BLOCKED_CIDRS")
  fi
  if [[ "$EXPLICIT_GPU_BUDGET" -eq 1 ]]; then
    conflict_args+=(--gpu-budget-gib "$GPU_BUDGET_GIB")
  fi
  if [[ "$INSTALL_WORKER_TIMER" == "yes" ]]; then
    conflict_args+=(--install-worker-timer)
  fi
  for h in "${LAN_HOSTS[@]}"; do
    conflict_args+=(--lan-host "$h")
  done

  local conf_rc=0
  local conf_json=""
  conf_json="$(python3 "${conflict_args[@]}")" || conf_rc=$?
  if [[ "$conf_rc" -eq 3 ]]; then
    python3 - "$conf_json" <<'PY' >&2
import json, sys
for msg in json.loads(sys.argv[1]).get("conflicts", []):
    print(f"[setup] WARNING: {msg}")
PY
    if [[ "$NON_INTERACTIVE" -eq 1 ]]; then
      echo "[setup] ERROR: Conflicting flags were passed against preserved ${ENV_FILE} under --non-interactive (edit ${ENV_FILE} manually or omit conflicting flags)." >&2
      exit 2
    fi
  elif [[ "$conf_rc" -ne 0 ]]; then
    exit "$conf_rc"
  fi

  # Informational GPU preset hint on preserved .env (never modifies .env, NFR-OPS-02)
  local gpu_hint_json=""
  gpu_hint_json="$(python3 "$RENDER_HELPER" detect-gpu 2>/dev/null || true)"
  if [[ -n "$gpu_hint_json" ]]; then
    python3 - "$meta_json" "$gpu_hint_json" <<'PY'
import json, sys
meta = json.loads(sys.argv[1])
gpu = json.loads(sys.argv[2])
gib = gpu.get("gpu_budget_gib")
preset = gpu.get("preset")
if gib is not None and isinstance(preset, dict):
    prov = " [provisional]" if preset.get("provisional") else ""
    print(
        f"[setup] Info: Detected ~{gib} GiB GPU -> suggested preset: "
        f"{preset['recommended_model']} @ {preset['recommended_num_ctx']} ctx "
        f"(tier {preset['tier_gib']} GiB{prov})."
    )
if meta.get("llm_gpu_budget_gib") is None:
    print(
        "[setup] Info: LLM_GPU_BUDGET_GIB is blank in preserved .env "
        "(AMD containers auto-detect sysfs VRAM; set LLM_GPU_BUDGET_GIB in .env on NVIDIA/non-sysfs hosts)."
    )
PY
  fi
}

check_existing_pgdata_volume() {
  # Guard against generating a new POSTGRES_PASSWORD over an existing initialized pgdata volume (G-02, DP-04)
  local pgdata_vol=""
  local proj=""
  local cfg_json=""
  cfg_json="$(cd "$REPO_ROOT" && POSTGRES_PASSWORD=probe-only docker compose config --format json 2>/dev/null || true)"
  if [[ -n "$cfg_json" ]]; then
    pgdata_vol="$(python3 - "$cfg_json" <<'PY'
import json, sys
try:
    data = json.loads(sys.argv[1])
    vol = (data.get("volumes") or {}).get("pgdata") or {}
    name = vol.get("name") or ""
    if not name and data.get("name"):
        name = f"{data['name']}_pgdata"
    print(name)
except Exception:
    pass
PY
)"
    proj="$(python3 - "$cfg_json" <<'PY'
import json, sys
try:
    data = json.loads(sys.argv[1])
    print(data.get("name") or "")
except Exception:
    pass
PY
)"
  fi
  if [[ -z "$proj" ]]; then
    proj="${COMPOSE_PROJECT_NAME:-$(basename "$REPO_ROOT" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')}"
  fi
  if [[ -z "$pgdata_vol" ]]; then
    pgdata_vol="${proj}_pgdata"
  fi
  if docker volume inspect "$pgdata_vol" >/dev/null 2>&1; then
    local existing_cids=""
    existing_cids="$(
      docker ps -a --filter "label=com.docker.compose.project=${proj}" \
        --format $'{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.oneoff"}}\t{{.ID}}' 2>/dev/null \
        | awk -F'\t' '$1 ~ /^(db|api|worker|web|eval-hhem)$/ && tolower($2) != "true" && $3 != "" {print $3}' || true
    )"
    echo "[setup] ERROR: Existing PostgreSQL Docker volume '${pgdata_vol}' detected, but '${ENV_FILE}' is missing." >&2
    echo "[setup]        Generating a fresh POSTGRES_PASSWORD would fail authentication against the existing database." >&2
    if [[ -n "$existing_cids" ]]; then
      echo "[setup]        Existing containers for project '${proj}' were found; you can recover .env from them." >&2
      echo "[setup]        To proceed safely, choose one of:" >&2
      echo "[setup]          1. Recover .env from existing containers: make recover-env (or scripts/setup-server.sh --recover-env)" >&2
      echo "[setup]          2. Restore your previous .env (or recreate ${ENV_FILE} with the original POSTGRES_PASSWORD)." >&2
      echo "[setup]          3. Restore from backups/ after removing the old volume." >&2
      echo "[setup]          4. Explicitly start fresh (DESTROYS ALL DATA): docker volume rm ${pgdata_vol}" >&2
    else
      echo "[setup]        To proceed safely, choose one of:" >&2
      echo "[setup]          1. Restore your previous .env (or recreate ${ENV_FILE} with the original POSTGRES_PASSWORD)." >&2
      echo "[setup]          2. Restore from backups/ after removing the old volume." >&2
      echo "[setup]          3. Explicitly start fresh (DESTROYS ALL DATA): docker volume rm ${pgdata_vol}" >&2
    fi
    echo "[setup]        Run 'make doctor' for a full deployment status summary." >&2
    exit 1
  fi
}

if [[ -f "$ENV_FILE" ]]; then
  inspect_existing_env
else
  check_existing_pgdata_volume
  DETECTED_IPV4="$(detect_primary_ipv4)"
  MDNS_HOST="$(detect_mdns_host)"

  if [[ "$NON_INTERACTIVE" -eq 0 && -t 0 ]]; then
    if [[ "${#LAN_HOSTS[@]}" -eq 0 ]]; then
      default_host="${DETECTED_IPV4:-localhost}"
      read -r -p "LAN host/IP for clients [${default_host}]: " user_host
      if [[ -n "${user_host// }" ]]; then
        LAN_HOSTS+=("$user_host")
      fi
    fi
    if [[ -z "$WORKER_MODE" ]]; then
      read -r -p "Worker mode (daemon/cron) [daemon]: " user_mode
      WORKER_MODE="${user_mode:-daemon}"
    fi
  fi

  EFFECTIVE_WORKER_MODE="${WORKER_MODE:-daemon}"

  # Detect host GPU & select catalog tier preset for fresh .env (1k §9.4, FR-MOD-06, MI-08, MI-14)
  # MI-14 invariant: LLM_GPU_BUDGET_GIB reaches .env ONLY via an explicit operator act
  # (--gpu-budget-gib or affirmative interactive confirmation naming value & source).
  # Otherwise it stays blank so the container detects it at runtime and 1k-Q4 applies.
  PRESET_GPU_BUDGET=""
  if [[ "$EXPLICIT_GPU_BUDGET" -eq 1 ]]; then
    PRESET_GPU_BUDGET="$GPU_BUDGET_GIB"
  fi
  PRESET_MODEL=""
  PRESET_NUM_CTX=""
  detect_args=("$RENDER_HELPER" detect-gpu)
  if [[ "$EXPLICIT_GPU_BUDGET" -eq 1 ]]; then
    detect_args+=(--gpu-budget-gib "$GPU_BUDGET_GIB")
  fi
  gpu_json="$(python3 "${detect_args[@]}" 2>/dev/null || true)"
  if [[ -n "$gpu_json" ]]; then
    detected_gib="$(python3 -c 'import json,sys; v=json.loads(sys.argv[1]).get("gpu_budget_gib"); print("" if v is None else v)' "$gpu_json")"
    detected_source="$(python3 -c 'import json,sys; v=json.loads(sys.argv[1]).get("source"); print("" if v is None else v)' "$gpu_json")"
    detected_tier="$(python3 -c 'import json,sys; v=json.loads(sys.argv[1]).get("tier_gib"); print("" if v is None else v)' "$gpu_json")"
    detected_model="$(python3 -c 'import json,sys; p=json.loads(sys.argv[1]).get("preset") or {}; print(p.get("recommended_model",""))' "$gpu_json")"
    detected_ctx="$(python3 -c 'import json,sys; p=json.loads(sys.argv[1]).get("preset") or {}; print(p.get("recommended_num_ctx",""))' "$gpu_json")"
    if [[ -n "$detected_gib" ]]; then
      if [[ "$EXPLICIT_GPU_BUDGET" -eq 0 ]]; then
        if [[ "$NON_INTERACTIVE" -eq 0 && -t 0 ]]; then
          read -r -p "Detected ~${detected_gib} GiB GPU (${detected_source}). Save LLM_GPU_BUDGET_GIB=${detected_gib} as a hard limit in .env? [y/N]: " user_save_budget
          if [[ "${user_save_budget,,}" == "y" || "${user_save_budget,,}" == "yes" ]]; then
            PRESET_GPU_BUDGET="$detected_gib"
          fi
        else
          echo "[setup] Detected ~${detected_gib} GiB GPU (${detected_source}); leaving LLM_GPU_BUDGET_GIB blank so runtime detection applies (pass --gpu-budget-gib to set a hard limit)."
        fi
      fi
      if [[ -n "$detected_model" && -n "$detected_ctx" ]]; then
        use_preset="y"
        if [[ "$NON_INTERACTIVE" -eq 0 && -t 0 ]]; then
          read -r -p "Detected ~${detected_gib} GiB GPU -> recommended preset: ${detected_model} @ ${detected_ctx} ctx (tier ${detected_tier} GiB). Use preset? [Y/n]: " user_preset
          if [[ "${user_preset,,}" == "n" || "${user_preset,,}" == "no" ]]; then
            use_preset="n"
          fi
        else
          echo "[setup] Detected ~${detected_gib} GiB GPU -> applying tier ${detected_tier} GiB preset: ${detected_model} @ ${detected_ctx} ctx."
        fi
        if [[ "$use_preset" == "y" ]]; then
          PRESET_MODEL="$detected_model"
          PRESET_NUM_CTX="$detected_ctx"
        fi
      else
        echo "[setup] Detected ~${detected_gib} GiB GPU (< 15.0 GiB; no tier preset); leaving LLM_CHAT_MODEL unchanged."
      fi
    else
      echo "[setup] Info: No host GPU memory detected; leaving LLM_GPU_BUDGET_GIB blank."
    fi
  fi

  gen_args=(
    "$RENDER_HELPER" generate
    --template "$REPO_ROOT/.env.example"
    --output "$ENV_FILE"
    --lan-port "$LAN_PORT"
    --worker-mode "$EFFECTIVE_WORKER_MODE"
    --detected-ipv4 "$DETECTED_IPV4"
    --mdns-host "$MDNS_HOST"
    --ssrf-blocked-cidrs "$SSRF_BLOCKED_CIDRS"
  )
  if [[ -n "$PRESET_GPU_BUDGET" ]]; then
    gen_args+=(--gpu-budget-gib "$PRESET_GPU_BUDGET")
  fi
  if [[ -n "$PRESET_MODEL" ]]; then
    gen_args+=(--llm-chat-model "$PRESET_MODEL")
  fi
  if [[ -n "$PRESET_NUM_CTX" ]]; then
    gen_args+=(--llm-num-ctx "$PRESET_NUM_CTX")
  fi
  for h in "${LAN_HOSTS[@]}"; do
    gen_args+=(--lan-host "$h")
  done

  gen_rc=0
  gen_out="$(python3 "${gen_args[@]}")" || gen_rc=$?
  if [[ "$gen_rc" -eq 10 ]]; then
    # Concurrent creator won atomic os.link() (O-09)
    inspect_existing_env
  elif [[ "$gen_rc" -ne 0 ]]; then
    exit "$gen_rc"
  else
    PRIMARY_LAN_HOST="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["primary_lan_host"])' "$gen_out")"
    EFFECTIVE_PORT="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["lan_port"])' "$gen_out")"
    EFFECTIVE_WORKER_MODE="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["worker_mode"])' "$gen_out")"
    echo "[setup] Created mode-0600 ${ENV_FILE} (worker_mode=${EFFECTIVE_WORKER_MODE}, primary_lan_host=${PRIMARY_LAN_HOST})."
    if [[ -n "$PRESET_MODEL" ]]; then
      echo "[setup] Note: Ensure the preset model is installed on your Ollama host before enrichment runs: ollama pull ${PRESET_MODEL}"
    fi
  fi
fi

# 4. Build shared backend + web images, stop old worker, start db, migrate BEFORE starting api/worker/web (O-01, O-10, Y-09, Y-09-F1)
cd "$REPO_ROOT"
echo "[setup] Building backend (shared by api & worker) and web images..."
docker compose build api web

echo "[setup] Stopping any running worker before database migrations..."
docker compose stop worker

echo "[setup] Starting db..."
docker compose up -d --wait db

echo "[setup] Running database migrations..."
docker compose run --rm -T api smartrss db migrate

echo "[setup] Starting api..."
docker compose up -d --wait api

echo "[setup] Enqueuing idempotent story-clustering backfill for unclustered working-set items..."
docker compose exec -T api smartrss cluster backfill --scope working-set

echo "[setup] Enqueuing idempotent LLM enrichment backfill for any unenriched unread items..."
docker compose exec -T api smartrss llm backfill --state unread

echo "[setup] Checking local LLM & embedding runtime readiness (non-fatal)..."
docker compose exec -T api smartrss llm health || true

echo "[setup] Checking local audio transcriber readiness (non-fatal)..."
docker compose exec -T api smartrss audio health || true

echo "[setup] Starting remaining services..."
docker compose up -d --wait

# Verify end-to-end health through web -> api -> db (subset check tolerating version field, O-10)
HEALTH_URL="${SETUP_HEALTH_URL:-http://127.0.0.1:${EFFECTIVE_PORT}/api/v1/health}"
HEALTH_TIMEOUT="${SETUP_HEALTH_TIMEOUT_SECONDS:-30}"
echo "[setup] Verifying health endpoint at ${HEALTH_URL}..."
if ! python3 - "$HEALTH_URL" "$HEALTH_TIMEOUT" <<'PY'
import json, sys, time, urllib.request

url = sys.argv[1]
deadline = time.monotonic() + float(sys.argv[2])
last_err = "no response"
while time.monotonic() <= deadline:
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8"))
                if payload.get("status") == "ok" and payload.get("db") == "ok":
                    sys.exit(0)
                last_err = f"unexpected payload: {payload!r}"
            else:
                last_err = f"HTTP {resp.status}"
    except Exception as exc:
        last_err = str(exc)
    time.sleep(1.0)
print(f"ERROR: Health check failed at {url}: {last_err}", file=sys.stderr)
sys.exit(1)
PY
then
  echo "[setup] Inspect container logs with: docker compose logs --tail=30 api web" >&2
  echo "[setup] Run 'make doctor' for a full deployment status summary." >&2
  exit 1
fi
echo "[setup] Health check passed."

# 5. Cron-mode systemd user timer (O-06, G-01)
LINGER_WARNING=0
TIMER_INSTALLED=0
EXISTING_CRON_FOUND=0
if [[ "$EFFECTIVE_WORKER_MODE" == "cron" ]]; then
  existing_cron=""
  if command -v crontab >/dev/null 2>&1; then
    existing_cron="$(crontab -l 2>/dev/null | grep -F 'smartrss worker run-once' || true)"
  fi
  if [[ -n "$existing_cron" ]]; then
    EXISTING_CRON_FOUND=1
  fi

  want_timer="$INSTALL_WORKER_TIMER"
  if [[ -z "$want_timer" ]]; then
    if [[ "$NON_INTERACTIVE" -eq 0 && -t 0 ]]; then
      read -r -p "Install 15-minute systemd user timer for cron-mode worker? [Y/n]: " ans
      if [[ -z "$ans" || "$ans" =~ ^[Yy] ]]; then
        want_timer="yes"
      else
        want_timer="no"
      fi
    else
      want_timer="no"
    fi
  fi

  if [[ "$want_timer" == "yes" ]]; then
    proceed_timer=1
    if [[ -n "$existing_cron" ]]; then
      echo "[setup] WARNING: Existing SmartRSS crontab entry detected:" >&2
      echo "  ${existing_cron}" >&2
      echo "[setup] Remove that crontab entry to avoid double-scheduling alongside smartrss-worker.timer." >&2
      if [[ "$NON_INTERACTIVE" -eq 0 && -t 0 ]]; then
        read -r -p "Continue installing smartrss-worker.timer anyway? [y/N]: " c_ans
        if [[ ! "$c_ans" =~ ^[Yy] ]]; then
          proceed_timer=0
        fi
      fi
    fi

    if [[ "$proceed_timer" -eq 1 ]]; then
      SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
      mkdir -p "$SYSTEMD_DIR"
      python3 "$RENDER_HELPER" render-unit \
        --template "$REPO_ROOT/deploy/systemd/smartrss-worker.service" \
        --output "$SYSTEMD_DIR/smartrss-worker.service" \
        --repo-root "$REPO_ROOT"
      install -m 0644 "$REPO_ROOT/deploy/systemd/smartrss-worker.timer" "$SYSTEMD_DIR/smartrss-worker.timer"
      systemctl --user daemon-reload
      systemctl --user enable --now smartrss-worker.timer
      TIMER_INSTALLED=1
      echo "[setup] Installed and enabled smartrss-worker.timer."

      linger_val=""
      if command -v loginctl >/dev/null 2>&1; then
        linger_val="$(loginctl show-user "${USER:-$(id -un)}" -p Linger --value 2>/dev/null || true)"
      fi
      if [[ "$linger_val" != "yes" ]]; then
        LINGER_WARNING=1
      fi
    fi
  fi
fi

# 5b. Optional host whisper-server user unit (1i, NFR-OPS-03, ID-11)
if [[ "$INSTALL_WHISPER_SERVICE" -eq 1 ]]; then
  SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  WHISPER_CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/smartrss-whisper"
  WHISPER_EMPTY_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/smartrss/whisper-empty"
  mkdir -p "$SYSTEMD_DIR" "$WHISPER_CFG_DIR"
  mkdir -p -m 0700 "$WHISPER_EMPTY_DIR"
  if [[ ! -f "$WHISPER_CFG_DIR/whisper.env" ]]; then
    install -m 0600 "$REPO_ROOT/deploy/systemd/smartrss-whisper.env.example" "$WHISPER_CFG_DIR/whisper.env"
    echo "[setup] Created mode-0600 ${WHISPER_CFG_DIR}/whisper.env (verify binary/model paths)."
  fi
  install -m 0644 "$REPO_ROOT/deploy/systemd/smartrss-whisper.service" "$SYSTEMD_DIR/smartrss-whisper.service"
  systemctl --user daemon-reload
  systemctl --user enable --now smartrss-whisper.service || true
  echo "[setup] Installed smartrss-whisper.service (bound to 172.17.0.1:8178)."
fi

# 6. Optional OPML feed import (via stdin, zero bind mounts)
if [[ -n "$OPML_FILE" ]]; then
  echo "[setup] Importing feeds from ${OPML_FILE}..."
  docker compose exec -T api smartrss feeds import-opml - < "$OPML_FILE"
fi

# 7. Pairing code & final summary
PAIR_OUTPUT=""
if [[ "$SKIP_PAIR" -eq 0 ]]; then
  PAIR_OUTPUT="$(docker compose exec -T api smartrss pair create --name "$DEVICE_NAME" --platform "$DEVICE_PLATFORM")"
fi

echo ""
echo "============================================================"
echo "SmartRSS Server Setup Complete"
echo "============================================================"
if [[ -n "$PAIR_OUTPUT" ]]; then
  echo "$PAIR_OUTPUT"
  echo ""
fi
echo "Connected LAN Web UI:  http://${PRIMARY_LAN_HOST}:${EFFECTIVE_PORT}"
echo "Local Web UI:          http://localhost:${EFFECTIVE_PORT}"
echo ""
echo "Install detached Ubuntu laptop client:"
echo "  make install-client API_ORIGIN=http://${PRIMARY_LAN_HOST}:${EFFECTIVE_PORT}"
echo ""
echo "Note: Configure a DHCP reservation on your router for ${PRIMARY_LAN_HOST}"
echo "      so LAN URLs, ALLOWED_HOSTS, and CORS_ALLOW_ORIGINS stay stable."
if [[ "$EFFECTIVE_WORKER_MODE" == "cron" && "$TIMER_INSTALLED" -eq 0 && "$EXISTING_CRON_FOUND" -eq 0 ]]; then
  echo ""
  echo "WARNING: Worker is NOT scheduled (WORKER_MODE=cron, no smartrss-worker.timer"
  echo "         installed and no SmartRSS crontab entry detected). Re-run with"
  echo "         --install-worker-timer or add a host crontab entry to poll feeds."
fi
if [[ "$LINGER_WARNING" -eq 1 ]]; then
  echo ""
  echo "WARNING: systemd user linger is NOT enabled for '${USER:-$(id -un)}'."
  echo "         smartrss-worker.timer will NOT fire after a reboot on a headless"
  echo "         server until you run:"
  echo "           sudo loginctl enable-linger ${USER:-$(id -un)}"
fi
echo ""
echo "Manual path (edit .env, make up, make migrate) remains fully supported."
