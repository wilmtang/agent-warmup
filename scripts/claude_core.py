"""Shared Claude CLI runner, outcome classifier, and re-exported scheduling helpers."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from codex_core import (  # noqa: E402, F401
    AUTH_BACKOFF_SECONDS,
    AUTH_ERROR_PATTERNS,
    BOUNDARY_BACKOFF_SECONDS,
    DEFAULT_BUFFER_SECONDS,
    DEFAULT_EFFORT,
    DEFAULT_INLINE_BUDGET_SECONDS,
    DEFAULT_MAX_AUTH_ERRORS,
    DEFAULT_MAX_RATE_LIMIT_ATTEMPTS,
    DEFAULT_MAX_TRANSIENT_ERRORS,
    DEFAULT_POST_RESET_DELAY_SECONDS,
    DEFAULT_PRE_SLEEP_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TZ,
    DEFAULT_WORKDIR,
    GENERIC_RATE_LIMIT_BACKOFF_SECONDS,
    RATE_LIMIT_PATTERNS,
    TRANSIENT_BACKOFF_SECONDS,
    TRANSIENT_ERROR_PATTERNS,
    ParsedReset,
    _build_runtime_path,
    atomic_write_json,
    detect_host_tz_name,
    filter_cron_lines,
    find_cli_bin,
    format_epoch,
    log_line,
    parse_reset_time,
    parse_schedule_time,
    read_crontab,
    read_json,
    remove_cron_block,
    resolve_tz,
    upsert_cron_block,
    write_crontab,
)

DEFAULT_CLAUDE_MODEL = "haiku"
DEFAULT_CLAUDE_PROMPT = "hi"
DEFAULT_CLAUDE_PERMISSION_MODE = "dontAsk"

FATAL_CLAUDE_RE = re.compile(
    r"unknown option|unexpected argument|unrecognized|command not found|no such file"
    r"|unknown model|model .* not found"
    r"|invalid (?:option|argument|flag|model|effort|permission)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ClaudeOutcome:
    kind: str  # "succeeded", "rate_limited", "transient_error", "auth_error", "fatal_error"
    message: str
    api_error_status: int | None = None
    cost_usd: float | None = None
    usage: dict | None = None
    raw_output: str = ""


def extract_json_payload(stdout: str) -> dict | None:
    """Parse a Claude CLI JSON object from stdout (whole output or trailing line)."""
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def classify_claude_result(returncode: int, stdout: str, stderr: str) -> ClaudeOutcome:
    """Classify a Claude CLI invocation into a scheduling outcome."""
    payload = extract_json_payload(stdout)
    api_status: int | None = None
    is_error = False
    cost_usd: float | None = None
    usage: dict | None = None
    result_text = ""

    if payload is not None:
        is_error = bool(payload.get("is_error"))
        raw_status = payload.get("api_error_status")
        if isinstance(raw_status, int):
            api_status = raw_status
        raw_cost = payload.get("total_cost_usd")
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
            cost_usd = float(raw_cost)
        raw_usage = payload.get("usage")
        if isinstance(raw_usage, dict):
            usage = raw_usage
        raw_result = payload.get("result")
        if isinstance(raw_result, str):
            result_text = raw_result
        elif payload.get("errors"):
            result_text = json.dumps(payload.get("errors"))
        elif payload.get("error"):
            err_val = payload.get("error")
            result_text = err_val if isinstance(err_val, str) else json.dumps(err_val)

    combined = "\n".join(part for part in (result_text, stdout.strip(), stderr.strip()) if part)

    if api_status == 429 or any(p.search(combined) for p in RATE_LIMIT_PATTERNS):
        return ClaudeOutcome(
            kind="rate_limited",
            message=result_text or combined,
            api_error_status=api_status,
            cost_usd=cost_usd,
            usage=usage,
            raw_output=combined,
        )

    if returncode == 0 and not is_error:
        return ClaudeOutcome(
            kind="succeeded",
            message=result_text or stdout.strip(),
            api_error_status=api_status,
            cost_usd=cost_usd,
            usage=usage,
            raw_output=combined,
        )

    if any(p.search(combined) for p in AUTH_ERROR_PATTERNS) or api_status in (401, 403):
        return ClaudeOutcome(
            kind="auth_error",
            message=result_text or combined,
            api_error_status=api_status,
            cost_usd=cost_usd,
            usage=usage,
            raw_output=combined,
        )

    if (
        returncode == 124
        or api_status in (408, 409, 500, 502, 503, 504, 529)
        or any(p.search(combined) for p in TRANSIENT_ERROR_PATTERNS)
    ):
        return ClaudeOutcome(
            kind="transient_error",
            message=result_text or combined,
            api_error_status=api_status,
            cost_usd=cost_usd,
            usage=usage,
            raw_output=combined,
        )

    if FATAL_CLAUDE_RE.search(combined):
        return ClaudeOutcome(
            kind="fatal_error",
            message=result_text or combined,
            api_error_status=api_status,
            cost_usd=cost_usd,
            usage=usage,
            raw_output=combined,
        )

    # Unknown non-zero exit: treat conservatively as transient so bounded retries can recover.
    return ClaudeOutcome(
        kind="transient_error",
        message=result_text or combined or f"claude exited with code {returncode}",
        api_error_status=api_status,
        cost_usd=cost_usd,
        usage=usage,
        raw_output=combined,
    )


def find_claude_bin(explicit: str | None = None, base_dir: Path | None = None) -> str:
    return find_cli_bin("claude", explicit=explicit, base_dir=base_dir)


def invoke_claude(
    claude_bin: str,
    model: str,
    prompt: str,
    effort: str,
    workdir: str,
    tz_name: str,
    timeout_seconds: int,
    permission_mode: str = DEFAULT_CLAUDE_PERMISSION_MODE,
    disable_tools: bool = True,
    ephemeral: bool = True,
    safe_mode: bool = True,
    disable_slash_commands: bool = True,
) -> ClaudeOutcome:
    """Invoke `claude -p --output-format json` non-interactively with TZ pinned."""
    cmd = [
        claude_bin,
        "-p",
        "--model", model,
        "--effort", effort,
        "--permission-mode", permission_mode,
    ]
    if disable_tools:
        cmd.extend(["--tools", ""])
    if ephemeral:
        cmd.append("--no-session-persistence")
    if safe_mode:
        cmd.append("--safe-mode")
    if disable_slash_commands:
        cmd.append("--disable-slash-commands")
    cmd.extend(["--output-format", "json", prompt])

    env = os.environ.copy()
    env["TZ"] = tz_name
    env["LC_ALL"] = "C.UTF-8"
    env["LANG"] = "C.UTF-8"
    env["PATH"] = _build_runtime_path(claude_bin, env.get("PATH"))

    proc = subprocess.Popen(
        cmd,
        cwd=workdir,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
        return classify_claude_result(proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = proc.communicate()
        return ClaudeOutcome(
            kind="transient_error",
            message=f"claude timed out after {timeout_seconds}s",
            raw_output=f"{stdout}\n{stderr}".strip(),
        )
