#!/usr/bin/env bash
# Read-only SmartRSS deployment status summary (DP-05).
# Usage: scripts/doctor.sh [--env-file PATH] [--client-config PATH] [--health-url URL]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: Missing required command 'python3'. Install: sudo apt install python3" >&2
  exit 1
fi

exec python3 "$REPO_ROOT/scripts/_doctor.py" --repo-root "$REPO_ROOT" "$@"
