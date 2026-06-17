#!/usr/bin/env bash
# Weekly driver — point cron at this file.
#
# Example crontab entry (Sunday 7am local):
#   0 7 * * 0 /path/to/alpha-xtract/scripts/run_weekly.sh >> /path/to/alpha-xtract/logs/weekly.log 2>&1
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

VENV_PY="$PROJECT_DIR/.venv/bin/xresearch"
CONFIG="${XRESEARCH_CONFIG:-$PROJECT_DIR/config/run_config.yaml}"

mkdir -p "$PROJECT_DIR/logs"

if [[ ! -x "$VENV_PY" ]]; then
    echo "xresearch binary not found in .venv; run: python -m venv .venv && .venv/bin/pip install -e '.[dev]'" >&2
    exit 2
fi
if [[ ! -f "$CONFIG" ]]; then
    echo "Config file not found: $CONFIG" >&2
    exit 3
fi

# Load .env if present so cron has X / LLM creds.
if [[ -f "$PROJECT_DIR/.env" ]]; then
    set -a
    # shellcheck disable=SC1091
    source "$PROJECT_DIR/.env"
    set +a
fi

echo "[$(date -Iseconds)] Starting xresearch run"
"$VENV_PY" run --config "$CONFIG"
echo "[$(date -Iseconds)] Done"
