#!/usr/bin/env bash
set -euo pipefail

# Ensure user-level and homebrew bin directories are on PATH (e.g. in cron)
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:${PATH}"

# Resolve paths from this script, so cron works from any current directory.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${CODEX_WARMUP_ENV:-${SCRIPT_DIR}/.env}"

if [ ! -f "${ENV_FILE}" ]; then
  echo "Missing ${ENV_FILE}. Copy scripts/.env.example to scripts/.env first."
  exit 2
fi

# shellcheck source=/dev/null
source "${ENV_FILE}"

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

enabled() {
  case "${1}" in
    1 | true | TRUE | yes | YES | on | ON) return 0 ;;
    *) return 1 ;;
  esac
}

# Relative log paths live next to this script; absolute paths are respected.
case "${CODEX_LOG_FILE}" in
  /*) log_file="${CODEX_LOG_FILE}" ;;
  *) log_file="${SCRIPT_DIR}/${CODEX_LOG_FILE}" ;;
esac

# Relative working directories are resolved from this script.
case "${CODEX_WORKDIR}" in
  /*) workdir="${CODEX_WORKDIR}" ;;
  *) workdir="${SCRIPT_DIR}/${CODEX_WORKDIR}" ;;
esac

mkdir -p "$(dirname -- "${log_file}")"
# Cap growth: failing runs log every retry, so keep one 1 MiB predecessor.
if [ -f "${log_file}" ] && [ "$(wc -c < "${log_file}")" -gt 1048576 ]; then
  mv -f -- "${log_file}" "${log_file}.1"
fi
exec >> "${log_file}" 2>&1

timestamp() {
  if [ -n "${CRON_TIMEZONE:-}" ]; then
    TZ="${CRON_TIMEZONE}" date -Is 2>/dev/null || TZ="${CRON_TIMEZONE}" date '+%Y-%m-%dT%H:%M:%S%z'
  else
    date -Is 2>/dev/null || date '+%Y-%m-%dT%H:%M:%S%z'
  fi
}

echo "=== $(timestamp) codex warmup starting ==="

attempt=1
max_attempts=$((CODEX_MAX_RETRIES + 1))

while :; do
  echo "attempt ${attempt} of ${max_attempts}"

  # Build the Codex command from conservative defaults; .env can loosen them.
  cmd=(
    codex -a "${CODEX_APPROVAL_POLICY}" exec
    --model "${CODEX_MODEL}"
    -c "model_reasoning_effort=\"${CODEX_REASONING_EFFORT}\""
    --sandbox "${CODEX_SANDBOX}"
    --cd "${workdir}"
  )

  enabled "${CODEX_SKIP_GIT_REPO_CHECK}" && cmd+=(--skip-git-repo-check)
  enabled "${CODEX_EPHEMERAL}" && cmd+=(--ephemeral)
  enabled "${CODEX_IGNORE_USER_CONFIG}" && cmd+=(--ignore-user-config)
  enabled "${CODEX_IGNORE_RULES}" && cmd+=(--ignore-rules)

  cmd+=("${CODEX_PROMPT}")

  # set -e would skip retry handling, so capture the command status manually.
  set +e
  if command -v timeout >/dev/null 2>&1; then
    timeout "${CODEX_ATTEMPT_TIMEOUT_SECONDS}s" "${cmd[@]}" < /dev/null
  else
    "${cmd[@]}" < /dev/null
  fi
  status=$?
  set -e

  if [ "${status}" -eq 0 ]; then
    echo "=== $(timestamp) codex warmup succeeded ==="
    exit 0
  fi

  echo "attempt ${attempt} failed with status ${status}"
  if [ "${attempt}" -ge "${max_attempts}" ]; then
    echo "=== $(timestamp) codex warmup failed after ${attempt} attempts ==="
    exit "${status}"
  fi

  attempt=$((attempt + 1))
  # Back off by a fixed interval; default is one minute.
  sleep "${CODEX_RETRY_DELAY_SECONDS}"
done
