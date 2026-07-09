#!/usr/bin/env bash
set -euo pipefail

# Resolve from this script so the repo can be cloned anywhere.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${CODEX_WARMUP_ENV:-${SCRIPT_DIR}/.env}"

if [ ! -f "${ENV_FILE}" ]; then
  echo "Missing ${ENV_FILE}. Copy scripts/.env.example to scripts/.env first."
  exit 2
fi

# shellcheck source=/dev/null
source "${ENV_FILE}"

: "${CRON_SCHEDULE:?Set CRON_SCHEDULE in scripts/.env}"
: "${CRON_BLOCK_NAME:?Set CRON_BLOCK_NAME in scripts/.env}"

# Replace only this tool's managed cron block; leave the user's other jobs alone.
tmp="$(mktemp)"
crontab -l 2>/dev/null | awk -v block="${CRON_BLOCK_NAME}" '
  $0 == "# BEGIN " block { skip = 1; next }
  $0 == "# END " block { skip = 0; next }
  !skip { print }
' > "${tmp}" || true

# Cron points at this clone's warmup script — one line per schedule.
{
  echo "# BEGIN ${CRON_BLOCK_NAME}"
  while IFS= read -r sched; do
    [ -z "${sched}" ] && continue
    echo "${sched} ${SCRIPT_DIR}/warmup.sh"
  done <<< "${CRON_SCHEDULE}"
  echo "# END ${CRON_BLOCK_NAME}"
} >> "${tmp}"

crontab "${tmp}"
rm -f "${tmp}"

echo "Installed cron entry:"
crontab -l | sed -n "/# BEGIN ${CRON_BLOCK_NAME}/,/# END ${CRON_BLOCK_NAME}/p"
