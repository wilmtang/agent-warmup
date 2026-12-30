#!/usr/bin/env bash
set -euo pipefail

# Ensure user-level and homebrew bin directories are available as fallbacks (e.g. in cron)
export PATH="${PATH}:${HOME}/.local/bin:${HOME}/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin"

# Resolve paths from this script, so cron works from any current directory.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${CODEX_WARMUP_ENV:-${SCRIPT_DIR}/.env}"

usage() {
  cat <<'EOF'
Usage: warmup.sh [OPTION]

Run or inspect the rolling 5-hour Codex warmup job.

Options:
  (none)            Run one warmup attempt immediately and update the rolling schedule
  --cron            Cron-tick mode: run only when next scheduled run is due
  --status          Print rolling schedule state and cron status (JSON)
  --set-next TIME   Manually set next run time in CRON_TIMEZONE (e.g. 03:04 or 2026-12-14T03:04)
  --init [...]      Initialize or preserve rolling state (passes remaining args to codex-warmup.py init)
  -h, --help        Show this help message
EOF
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  usage
  exit 0
fi

if [ ! -f "${ENV_FILE}" ]; then
  echo "Missing ${ENV_FILE}. Copy scripts/.env.example to scripts/.env first." >&2
  exit 2
fi

# Export .env settings so codex-warmup.py reads them cleanly.
set -a
# shellcheck source=/dev/null
source "${ENV_FILE}"
set +a

# Fail early when local config is incomplete.
: "${CODEX_MODEL:?Set CODEX_MODEL in scripts/.env}"
: "${CODEX_PROMPT:?Set CODEX_PROMPT in scripts/.env}"
: "${CODEX_REASONING_EFFORT:?Set CODEX_REASONING_EFFORT in scripts/.env}"
: "${CODEX_WORKDIR:?Set CODEX_WORKDIR in scripts/.env}"
: "${CODEX_APPROVAL_POLICY:?Set CODEX_APPROVAL_POLICY in scripts/.env}"
: "${CODEX_SANDBOX:?Set CODEX_SANDBOX in scripts/.env}"
: "${CODEX_EPHEMERAL:?Set CODEX_EPHEMERAL in scripts/.env}"
: "${CODEX_IGNORE_USER_CONFIG:?Set CODEX_IGNORE_USER_CONFIG in scripts/.env}"
: "${CODEX_IGNORE_RULES:?Set CODEX_IGNORE_RULES in scripts/.env}"
: "${CODEX_SKIP_GIT_REPO_CHECK:?Set CODEX_SKIP_GIT_REPO_CHECK in scripts/.env}"
: "${CODEX_LOG_FILE:?Set CODEX_LOG_FILE in scripts/.env}"
: "${CODEX_MAX_RETRIES:?Set CODEX_MAX_RETRIES in scripts/.env}"
: "${CODEX_RETRY_DELAY_SECONDS:?Set CODEX_RETRY_DELAY_SECONDS in scripts/.env}"
: "${CODEX_ATTEMPT_TIMEOUT_SECONDS:?Set CODEX_ATTEMPT_TIMEOUT_SECONDS in scripts/.env}"

if ! PYTHON_BIN="$(command -v python3)"; then
  echo "ERROR: python3 not found on PATH." >&2
  exit 127
fi

RUNNER="${SCRIPT_DIR}/codex-warmup.py"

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
