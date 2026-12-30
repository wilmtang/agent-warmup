#!/usr/bin/env bash
set -euo pipefail

# Ensure user-level and homebrew bin directories are available as fallbacks (e.g. in cron)
export PATH="${PATH}:${HOME}/.local/bin:${HOME}/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin"

# Resolve paths from this script, so cron works from any current directory.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${CLAUDE_WARMUP_ENV:-${SCRIPT_DIR}/.env.claude}"

usage() {
  cat <<'EOF'
Usage: claude-warmup.sh [OPTION]

Run or inspect the rolling 5-hour Claude warmup job.

Options:
  (none)            Run one warmup attempt immediately and update the rolling schedule
  --cron            Cron-tick mode: run only when next scheduled run is due
  --status          Print rolling schedule state and cron status (JSON)
  --set-next TIME   Manually set next run time in CRON_TIMEZONE (e.g. 03:04 or 2026-12-14T03:04)
  --init [...]      Initialize or preserve rolling state (passes remaining args to claude-warmup.py init)
  -h, --help        Show this help message
EOF
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  usage
  exit 0
fi

if [ ! -f "${ENV_FILE}" ]; then
  echo "Missing ${ENV_FILE}. Copy scripts/.env.claude.example to scripts/.env.claude first." >&2
  exit 2
fi

# Export .env.claude settings so claude-warmup.py reads them cleanly.
set -a
# shellcheck source=/dev/null
source "${ENV_FILE}"
set +a

# Fail early when local config is incomplete.
: "${CLAUDE_MODEL:?Set CLAUDE_MODEL in scripts/.env.claude}"
: "${CLAUDE_PROMPT:?Set CLAUDE_PROMPT in scripts/.env.claude}"
: "${CLAUDE_EFFORT:?Set CLAUDE_EFFORT in scripts/.env.claude}"
: "${CLAUDE_WORKDIR:?Set CLAUDE_WORKDIR in scripts/.env.claude}"
: "${CLAUDE_PERMISSION_MODE:?Set CLAUDE_PERMISSION_MODE in scripts/.env.claude}"
: "${CLAUDE_DISABLE_TOOLS:?Set CLAUDE_DISABLE_TOOLS in scripts/.env.claude}"
: "${CLAUDE_EPHEMERAL:?Set CLAUDE_EPHEMERAL in scripts/.env.claude}"
: "${CLAUDE_SAFE_MODE:?Set CLAUDE_SAFE_MODE in scripts/.env.claude}"
: "${CLAUDE_DISABLE_SLASH_COMMANDS:?Set CLAUDE_DISABLE_SLASH_COMMANDS in scripts/.env.claude}"
: "${CLAUDE_LOG_FILE:?Set CLAUDE_LOG_FILE in scripts/.env.claude}"
: "${CLAUDE_MAX_RETRIES:?Set CLAUDE_MAX_RETRIES in scripts/.env.claude}"
: "${CLAUDE_RETRY_DELAY_SECONDS:?Set CLAUDE_RETRY_DELAY_SECONDS in scripts/.env.claude}"
: "${CLAUDE_ATTEMPT_TIMEOUT_SECONDS:?Set CLAUDE_ATTEMPT_TIMEOUT_SECONDS in scripts/.env.claude}"

if ! PYTHON_BIN="$(command -v python3)"; then
  echo "ERROR: python3 not found on PATH." >&2
  exit 127
fi

RUNNER="${SCRIPT_DIR}/claude-warmup.py"

case "${1:-}" in
  "")
    exec "${PYTHON_BIN}" "${RUNNER}" run
    ;;
  --cron)
    shift
    exec "${PYTHON_BIN}" "${RUNNER}" run --cron "$@"
    ;;
  --status)
    shift
    exec "${PYTHON_BIN}" "${RUNNER}" status "$@"
    ;;
  --set-next)
    shift
    if [ $# -ne 1 ]; then
      echo "ERROR: --set-next requires exactly one timestamp/time argument." >&2
      exit 2
    fi
    exec "${PYTHON_BIN}" "${RUNNER}" set-next "$1"
    ;;
  --init)
    shift
    exec "${PYTHON_BIN}" "${RUNNER}" init "$@"
    ;;
  *)
    echo "Unknown option: $1" >&2
    usage >&2
    exit 2
    ;;
esac
