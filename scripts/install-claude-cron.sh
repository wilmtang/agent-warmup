#!/usr/bin/env bash
set -euo pipefail

# Ensure user-level and homebrew bin directories are available as fallbacks
export PATH="${PATH}:${HOME}/.local/bin:${HOME}/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin"

# Resolve from this script so the repo can be cloned anywhere.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CUSTOM_ENV_SET=false
if [ -n "${CLAUDE_WARMUP_ENV:-}" ]; then
  CUSTOM_ENV_SET=true
fi
RAW_ENV_FILE="${CLAUDE_WARMUP_ENV:-${SCRIPT_DIR}/.env.claude}"
CRONTAB_BIN="${CRONTAB_BIN:-crontab}"

usage() {
  cat <<'EOF'
Usage: install-claude-cron.sh [OPTION]

Install or update the rolling 5-hour Claude warmup cron ticker.

Options:
  (none)         Install/update the rolling cron ticker and preserve any future scheduled run
  --at TIME      Set the next scheduled run to TIME in CRON_TIMEZONE (e.g. 03:04 or 2026-12-14T03:04)
  --now          Force the next run to trigger on the immediate next cron tick
  --remove       Remove the managed Claude warmup cron block
  -h, --help     Show this help message
EOF
}

INIT_ARGS=()
HAS_AT=false
HAS_NOW=false
REMOVE_ONLY=false
while [ $# -gt 0 ]; do
  case "$1" in
    --at)
      if [ $# -lt 2 ]; then
        echo "ERROR: --at requires a timestamp/time argument." >&2
        exit 2
      fi
      HAS_AT=true
      INIT_ARGS=(--at "$2")
      shift 2
      ;;
    --now)
      HAS_NOW=true
      INIT_ARGS=(--now)
      shift
      ;;
    --remove|--uninstall)
      REMOVE_ONLY=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if $HAS_AT && $HAS_NOW; then
  echo "ERROR: --at and --now are mutually exclusive." >&2
  exit 2
fi

if ! PYTHON_BIN="$(command -v python3)"; then
  echo "ERROR: python3 not found on PATH." >&2
  exit 127
fi

# Canonicalize relative CLAUDE_WARMUP_ENV so cron (whose CWD is $HOME) resolves it reliably.
ENV_FILE="$("${PYTHON_BIN}" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "${RAW_ENV_FILE}")"

if $REMOVE_ONLY; then
  if [ -f "${ENV_FILE}" ]; then
    set -a
    # shellcheck source=/dev/null
    source "${ENV_FILE}"
    set +a
  fi
  BLOCK_NAME="${CRON_BLOCK_NAME:-claude-warmup}"
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON_BIN}" - "$CRONTAB_BIN" "$BLOCK_NAME" <<'PY'
import sys
from claude_core import remove_cron_block
removed = remove_cron_block(block_name=sys.argv[2], crontab_bin=sys.argv[1])
print(f"Removed cron block {sys.argv[2]!r} (existed={removed}).")
PY
  exit 0
fi

if [ ! -f "${ENV_FILE}" ]; then
  echo "Missing ${ENV_FILE}. Copy scripts/.env.claude.example to scripts/.env.claude first." >&2
  exit 2
fi

set -a
# shellcheck source=/dev/null
source "${ENV_FILE}"
set +a

: "${CRON_BLOCK_NAME:?Set CRON_BLOCK_NAME in scripts/.env.claude}"

if [ -n "${CRON_SCHEDULE:-}" ]; then
  echo "NOTE: CRON_SCHEDULE is ignored; using rolling ${CLAUDE_INTERVAL_SECONDS:-18060}s schedule." >&2
fi

if $CUSTOM_ENV_SET; then
  export CLAUDE_WARMUP_ENV="${ENV_FILE}"
fi

# Resolve claude binary (honoring explicit CLAUDE_BIN from .env.claude if set) before installing cron.
CLAUDE_BIN="$(PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON_BIN}" - "$SCRIPT_DIR" <<'PY'
import os
from pathlib import Path
import sys
from claude_core import find_claude_bin
try:
    print(find_claude_bin(os.environ.get("CLAUDE_BIN") or None, base_dir=Path(sys.argv[1])))
except FileNotFoundError as exc:
    sys.stderr.write(f"ERROR: {exc}\n")
    sys.exit(1)
PY
)"

INIT_JSON="$("${SCRIPT_DIR}/claude-warmup.sh" --init ${INIT_ARGS[@]+"${INIT_ARGS[@]}"})"

PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON_BIN}" - \
  "$CRONTAB_BIN" \
  "$CRON_BLOCK_NAME" \
  "$CLAUDE_BIN" \
  "$PYTHON_BIN" \
  "${SCRIPT_DIR}/claude-warmup.sh" \
  "$INIT_JSON" \
  "$($CUSTOM_ENV_SET && echo "$ENV_FILE" || echo "")" <<'PY'
import json
import os
from pathlib import Path
import shlex
import sys

from claude_core import _build_runtime_path, upsert_cron_block

crontab_bin, block_name, claude_bin, python_bin, warmup_sh, init_raw, custom_env = sys.argv[1:8]
init_info = json.loads(init_raw)
state_dir = Path(init_info["state_dir"])
cron_log = state_dir / "cron.log"

python_dir = str(Path(os.path.abspath(python_bin)).parent)
cron_path = _build_runtime_path(claude_bin, extra_dirs=(python_dir,))

env_parts = [f"PATH={shlex.quote(cron_path)}", "LC_ALL=C.UTF-8"]
if custom_env:
    env_parts.append(f"CLAUDE_WARMUP_ENV={shlex.quote(custom_env)}")
# Pin resolved state_dir when XDG_STATE_HOME was active or CLAUDE_STATE_DIR was set so cron never splits state.
if os.environ.get("XDG_STATE_HOME") or os.environ.get("CLAUDE_STATE_DIR"):
    env_parts.append(f"CLAUDE_STATE_DIR={shlex.quote(str(state_dir))}")

cron_line = (
    f"* * * * * {' '.join(env_parts)} "
    f"{shlex.quote(warmup_sh)} --cron >> {shlex.quote(str(cron_log))} 2>&1"
)

upsert_cron_block(cron_line, block_name=block_name, crontab_bin=crontab_bin)

print(f"Installed rolling cron block {block_name!r}:")
print(cron_line)
print("")
print(f"Next scheduled run: {init_info['next_run_iso']} ({init_info['action']}, reason={init_info['schedule_reason']})")
print(f"Rolling interval:   {init_info['interval_seconds']}s")
print(f"State dir:          {init_info['state_dir']}")
print(f"Log file:           {init_info['log_file']}")
PY
