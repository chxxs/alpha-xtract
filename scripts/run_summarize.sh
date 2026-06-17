#!/usr/bin/env bash
# Summarize driver — point cron at this file to digest bookmarks on a schedule.
#
# This is the digest sibling of run_weekly.sh. It calls `xresearch summarize`
# directly (so it works regardless of the config `mode:` value). The JSON state
# tracker (data/summary_state.json) means each run only summarizes bookmarks it
# has not already covered.
#
# Example crontab entry (8am local, combined daily digest):
#   0 8 * * * /path/to/alpha-xtract/scripts/run_summarize.sh >> /path/to/alpha-xtract/logs/summarize.log 2>&1
#
# Optional env overrides:
#   XRESEARCH_CONFIG            path to config.yaml (default: config/run_config.yaml)
#   XRESEARCH_SUMMARIZE_TOPIC   topic/keyword filter (default: none -> all)
#   XRESEARCH_SUMMARIZE_ARGS    extra args passed verbatim (e.g. "--each --since 2026-06-01")
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

XRESEARCH="$PROJECT_DIR/.venv/bin/xresearch"
CONFIG="${XRESEARCH_CONFIG:-$PROJECT_DIR/config/run_config.yaml}"

mkdir -p "$PROJECT_DIR/logs"

if [[ ! -x "$XRESEARCH" ]]; then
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

ARGS=(summarize --config "$CONFIG")
if [[ -n "${XRESEARCH_SUMMARIZE_TOPIC:-}" ]]; then
    ARGS+=(--topic "$XRESEARCH_SUMMARIZE_TOPIC")
fi
# shellcheck disable=SC2206
if [[ -n "${XRESEARCH_SUMMARIZE_ARGS:-}" ]]; then
    ARGS+=(${XRESEARCH_SUMMARIZE_ARGS})
fi

echo "[$(date -Iseconds)] Starting xresearch summarize"
"$XRESEARCH" "${ARGS[@]}"
echo "[$(date -Iseconds)] Done"
