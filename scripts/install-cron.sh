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

# ---------------------------------------------------------------------------
# Timezone helpers
# ---------------------------------------------------------------------------

# Detect the host's IANA timezone (e.g. Etc/UTC, America/New_York).
detect_host_tz() {
  if command -v timedatectl >/dev/null 2>&1; then
    local tz
    tz=$(timedatectl show -p Timezone --value 2>/dev/null) ||
      tz=$(timedatectl 2>/dev/null | awk '/Time zone/{print $3}')
    [ -n "${tz:-}" ] && echo "$tz" && return
  fi
  [ -f /etc/timezone ] && cat /etc/timezone && return
  if [ -L /etc/localtime ]; then
    local target
    target=$(readlink -f /etc/localtime 2>/dev/null || readlink /etc/localtime)
    echo "$target" | sed 's|.*/zoneinfo/||' && return
  fi
  echo "UTC"
}

# Convert a five-field cron expression between IANA timezones.
# Usage: convert_cron "min hour dom mon dow" "Source/TZ" "Target/TZ"
# Requires GNU date.  Expressions with ranges, steps, or lists in the
# hour/minute fields are passed through unchanged.
convert_cron() {
  local expr="$1" from_tz="$2" to_tz="$3"
  local min hour dom mon dow
  read -r min hour dom mon dow <<< "$expr"

  if ! [[ "$hour" =~ ^[0-9]+$ && "$min" =~ ^[0-9]+$ ]]; then
    echo "$expr"
    return
  fi

  # Reference Wednesday (2026-07-08) — mid-month, mid-week, so a +/-1-day
  # shift from a timezone offset won't cross a month or week boundary.
  local src_dt
  src_dt=$(printf '2026-07-08 %02d:%02d:00' "$hour" "$min")

  local new_min new_hour new_day
  if ! read -r new_min new_hour new_day < <(
    TZ="$to_tz" date -d "TZ=\"$from_tz\" $src_dt" '+%M %H %d' 2>/dev/null
  ); then
    echo "WARNING: timezone conversion failed for '${expr}'; using as-is" >&2
    echo "$expr"
    return
  fi

  new_min=$((10#$new_min))
  new_hour=$((10#$new_hour))
  local day_shift=$(( 10#$new_day - 8 ))

  # Adjust day-of-week when the time crosses midnight.
  local new_dow="$dow"
  if [[ "$dow" != "*" ]] && [[ $day_shift -ne 0 ]]; then
    local d=$(( dow == 7 ? 0 : dow ))
    new_dow=$(( (d + day_shift % 7 + 7) % 7 ))
  fi

  # Adjust day-of-month when the time crosses midnight.
  local new_dom="$dom"
  if [[ "$dom" != "*" ]] && [[ $day_shift -ne 0 ]]; then
    new_dom=$(( 10#$dom + day_shift ))
    if [[ $new_dom -lt 1 || $new_dom -gt 31 ]]; then
      echo "WARNING: day-of-month ${dom} shifted to ${new_dom} (month boundary)" >&2
    fi
  fi

  echo "$new_min $new_hour $new_dom $mon $new_dow"
}

# Pretty-print a cron expression as a human-readable time string.
format_cron() {
  local min hour dom mon dow
  read -r min hour dom mon dow <<< "$1"

  if ! [[ "$hour" =~ ^[0-9]+$ && "$min" =~ ^[0-9]+$ ]]; then
    echo "$1"
    return
  fi

  local h12=$hour ampm="AM"
  if [[ $hour -ge 12 ]]; then
    ampm="PM"
    [[ $hour -gt 12 ]] && h12=$((hour - 12))
  fi
  [[ $hour -eq 0 ]] && h12=12

  local time_str
  time_str=$(printf '%d:%02d %s' "$h12" "$min" "$ampm")

  local dow_names=("Sun" "Mon" "Tue" "Wed" "Thu" "Fri" "Sat" "Sun")
  local prefix="daily"
  if [[ "$dow" != "*" ]]; then
    prefix="${dow_names[$dow]}"
  fi
  if [[ "$dom" != "*" ]]; then
    prefix="day ${dom}"
    [[ "$dow" != "*" ]] && prefix="${prefix}, ${dow_names[$dow]}"
  fi

  echo "${prefix} at ${time_str}"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

HOST_TZ=$(detect_host_tz)
CRON_TZ="${CRON_TIMEZONE:-}"
need_convert=false
if [[ -n "$CRON_TZ" && "$CRON_TZ" != "$HOST_TZ" ]]; then
  need_convert=true
  # Verify GNU date is available for timezone conversion.
  if ! date -d "2026-01-01" '+%s' >/dev/null 2>&1; then
    echo "ERROR: timezone conversion requires GNU date." >&2
    echo "On macOS, install coreutils: brew install coreutils" >&2
    exit 1
  fi
fi

# Cron's default PATH (/usr/bin:/bin) can miss codex or find a stale copy,
# so pin the PATH to the codex this shell resolves.
if ! CODEX_BIN="$(command -v codex)"; then
  echo "ERROR: codex not found on PATH; install it before installing cron." >&2
  exit 1
fi
CRON_PATH="$(dirname -- "${CODEX_BIN}"):/usr/bin:/bin"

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
    if $need_convert; then
      sched=$(convert_cron "$sched" "$CRON_TZ" "$HOST_TZ")
    fi
    echo "${sched} PATH=${CRON_PATH} ${SCRIPT_DIR}/warmup.sh"
  done <<< "${CRON_SCHEDULE}"
  echo "# END ${CRON_BLOCK_NAME}"
} >> "${tmp}"

crontab "${tmp}"
rm -f "${tmp}"

# Report what was installed.
echo "Installed cron entries (host timezone: ${HOST_TZ}):"
crontab -l | sed -n "/# BEGIN ${CRON_BLOCK_NAME}/,/# END ${CRON_BLOCK_NAME}/p"

# Show the schedule in the user's preferred timezone.
display_tz="${CRON_TZ:-${HOST_TZ}}"
echo ""
echo "Schedule (${display_tz}):"
while IFS= read -r sched; do
  [ -z "${sched}" ] && continue
  printf '  %-16s  %s\n' "$sched" "$(format_cron "$sched")"
done <<< "${CRON_SCHEDULE}"
