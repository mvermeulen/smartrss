#!/usr/bin/env bash
# Idempotent installer, updater, and rollback script for the SmartRSS localhost runner (U-18, 1c §4.3).
# Usage:
#   scripts/install-client.sh [--api-origin URL]                   # Build frontend/dist locally with npm ci && npm run build
#   scripts/install-client.sh --from-dist DIR [--api-origin URL]   # Install from an existing pre-built dist directory
#   scripts/install-client.sh --from-docker [--api-origin URL]     # Extract /usr/share/nginx/html from built smartrss web image
#   scripts/install-client.sh --rollback                           # Swap dist.prev back to dist and restart runner
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SHARE_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/smartrss"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/smartrss-client"
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
APPS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

SOURCE_MODE="local"
FROM_DIST=""
API_ORIGIN=""
DO_ROLLBACK=0
TMP_DOCKER_CID=""

resolve_client_port() {
  local port="4180"
  if [[ -f "$CONFIG_DIR/config.env" ]]; then
    local cfg_port
    cfg_port="$(grep -E '^SMARTRSS_CLIENT_PORT=' "$CONFIG_DIR/config.env" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]' || true)"
    if [[ -n "$cfg_port" ]]; then
      port="$cfg_port"
    fi
  fi
  printf '%s\n' "$port"
}

wait_for_client_runner() {
  local port="$1"
  local timeout="${SMARTRSS_READY_TIMEOUT_SECONDS:-5}"
  if ! python3 - "$port" "$timeout" <<'PY'
import sys
import time
import urllib.request

port = int(sys.argv[1])
timeout = float(sys.argv[2])
url = f"http://127.0.0.1:{port}/"
deadline = time.monotonic() + timeout
last_err = None

while True:
    try:
        with urllib.request.urlopen(url, timeout=1.0) as resp:
            if 200 <= resp.status < 500:
                sys.exit(0)
    except Exception as exc:
        last_err = exc
    if time.monotonic() >= deadline:
        sys.stderr.write(
            f"ERROR: SmartRSS client runner did not become ready at http://localhost:{port}/ "
            f"within {timeout:.1f}s ({last_err})\n"
        )
        sys.exit(1)
    time.sleep(0.1)
PY
  then
    exit 1
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --from-dist)
      SOURCE_MODE="dist"
      FROM_DIST="${2:-}"
      shift 2
      ;;
    --from-docker)
      SOURCE_MODE="docker"
      shift
      ;;
    --api-origin)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "ERROR: --api-origin requires a URL argument (e.g. http://smartrss.lan:8080)" >&2
        exit 2
      fi
      API_ORIGIN="$2"
      shift 2
      ;;
    --api-origin=*)
      API_ORIGIN="${1#--api-origin=}"
      if [[ -z "$API_ORIGIN" ]]; then
        echo "ERROR: --api-origin requires a URL argument (e.g. http://smartrss.lan:8080)" >&2
        exit 2
      fi
      shift
      ;;
    --rollback)
      DO_ROLLBACK=1
      shift
      ;;
    -h|--help)
      sed -n '2,7p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

if [[ "$DO_ROLLBACK" -eq 1 ]]; then
  if [[ ! -d "$SHARE_DIR/dist.prev" ]]; then
    echo "ERROR: No previous bundle found at $SHARE_DIR/dist.prev" >&2
    exit 1
  fi
  rm -rf "$SHARE_DIR/dist.bad"
  if [[ -d "$SHARE_DIR/dist" ]]; then
    mv "$SHARE_DIR/dist" "$SHARE_DIR/dist.bad"
  fi
  mv "$SHARE_DIR/dist.prev" "$SHARE_DIR/dist"
  rm -rf "$SHARE_DIR/dist.bad"
  systemctl --user restart smartrss-client.service
  CLIENT_PORT="$(resolve_client_port)"
  wait_for_client_runner "$CLIENT_PORT"
  echo "Rolled back SmartRSS client runner to previous bundle and restarted smartrss-client.service (http://localhost:${CLIENT_PORT})."
  exit 0
fi

if [[ "$SOURCE_MODE" == "local" ]]; then
  "$REPO_ROOT/scripts/check-prereqs.sh" --mode client
else
  "$REPO_ROOT/scripts/check-prereqs.sh" --mode client --no-node-build
fi

NORMALIZED_API_ORIGIN=""
if [[ -n "$API_ORIGIN" ]]; then
  if ! NORMALIZED_API_ORIGIN="$(
    PYTHONPATH="$REPO_ROOT/client-runner" python3 -c \
      'import sys; from smartrss_client_runner import validate_api_origin; print(validate_api_origin(sys.argv[1]))' \
      "$API_ORIGIN"
  )"; then
    echo "ERROR: Invalid --api-origin value: '$API_ORIGIN'" >&2
    exit 2
  fi
fi

mkdir -p "$SHARE_DIR" "$CONFIG_DIR" "$SYSTEMD_DIR" "$APPS_DIR"
rm -rf "$SHARE_DIR/dist.new"
mkdir -p "$SHARE_DIR/dist.new"

case "$SOURCE_MODE" in
  local)
    npm --prefix "$REPO_ROOT/frontend" ci
    npm --prefix "$REPO_ROOT/frontend" run build
    cp -a "$REPO_ROOT/frontend/dist/." "$SHARE_DIR/dist.new/"
    ;;
  dist)
    if [[ -z "$FROM_DIST" || ! -f "$FROM_DIST/index.html" ]]; then
      echo "ERROR: --from-dist directory must contain index.html (got '$FROM_DIST')" >&2
      exit 1
    fi
    cp -a "$FROM_DIST/." "$SHARE_DIR/dist.new/"
    ;;
  docker)
    "$REPO_ROOT/scripts/check-prereqs.sh" --mode server
    COMPOSE_ARGS=(-f "$REPO_ROOT/docker-compose.yml")
    export POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-smartrss-client-build-placeholder}"
    docker compose "${COMPOSE_ARGS[@]}" build web
    WEB_IMAGE="$(
      docker compose "${COMPOSE_ARGS[@]}" config --format json | python3 -c '
import json, sys
cfg = json.load(sys.stdin)
svc = (cfg.get("services") or {}).get("web") or {}
image = (svc.get("image") or "").strip()
if not image:
    proj = (cfg.get("name") or "").strip()
    if proj:
        image = f"{proj}-web"
print(image)
'
    )"
    if [[ -z "$WEB_IMAGE" ]]; then
      echo "ERROR: Failed to resolve built web image name for --from-docker." >&2
      exit 1
    fi
    TMP_DOCKER_CID="$(docker create "$WEB_IMAGE")"
    if [[ -z "$TMP_DOCKER_CID" ]]; then
      echo "ERROR: Failed to create temporary container from web image '$WEB_IMAGE' for --from-docker." >&2
      exit 1
    fi
    trap '[[ -n "${TMP_DOCKER_CID:-}" ]] && docker rm "$TMP_DOCKER_CID" >/dev/null 2>&1 || true' EXIT
    docker cp "$TMP_DOCKER_CID:/usr/share/nginx/html/." - | tar -x -C "$SHARE_DIR/dist.new" --no-same-owner
    ;;
esac

# Atomic swap preserving dist.prev for rollback
rm -rf "$SHARE_DIR/dist.prev"
if [[ -d "$SHARE_DIR/dist" ]]; then
  mv "$SHARE_DIR/dist" "$SHARE_DIR/dist.prev"
fi
mv "$SHARE_DIR/dist.new" "$SHARE_DIR/dist"

install -m 0755 "$REPO_ROOT/client-runner/smartrss_client_runner.py" "$SHARE_DIR/smartrss_client_runner.py"

if [[ ! -f "$CONFIG_DIR/config.env" ]]; then
  install -m 0644 "$REPO_ROOT/deploy/systemd/smartrss-client.env.example" "$CONFIG_DIR/config.env"
  echo "Created $CONFIG_DIR/config.env."
else
  echo "Preserved existing $CONFIG_DIR/config.env."
fi

if [[ -n "$NORMALIZED_API_ORIGIN" ]]; then
  python3 -c '
import pathlib, sys
cfg_path = pathlib.Path(sys.argv[1])
origin = sys.argv[2]
lines = cfg_path.read_text(encoding="utf-8").splitlines()
replaced = False
out = []
for line in lines:
    if line.startswith("SMARTRSS_API_ORIGIN="):
        out.append(f"SMARTRSS_API_ORIGIN={origin}")
        replaced = True
    else:
        out.append(line)
if not replaced:
    out.append(f"SMARTRSS_API_ORIGIN={origin}")
cfg_path.write_text("\n".join(out) + "\n", encoding="utf-8")
' "$CONFIG_DIR/config.env" "$NORMALIZED_API_ORIGIN"
  echo "Configured SMARTRSS_API_ORIGIN=$NORMALIZED_API_ORIGIN in $CONFIG_DIR/config.env."
fi

install -m 0644 "$REPO_ROOT/deploy/systemd/smartrss-client.service" "$SYSTEMD_DIR/smartrss-client.service"
install -m 0644 "$REPO_ROOT/deploy/desktop/smartrss.desktop" "$APPS_DIR/smartrss.desktop"

systemctl --user daemon-reload
systemctl --user enable smartrss-client.service
systemctl --user restart smartrss-client.service

CLIENT_PORT="$(resolve_client_port)"
wait_for_client_runner "$CLIENT_PORT"

echo "SmartRSS client installed and running at http://localhost:${CLIENT_PORT}"
