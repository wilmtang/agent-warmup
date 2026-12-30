"""Shared rolling 5-hour warmup scheduler engine for Codex and Claude runners."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from codex_core import (  # noqa: E402
    AUTH_BACKOFF_SECONDS,
    BOUNDARY_BACKOFF_SECONDS,
    DEFAULT_MAX_AUTH_ERRORS,
    DEFAULT_PRE_SLEEP_SECONDS,
    GENERIC_RATE_LIMIT_BACKOFF_SECONDS,
    atomic_write_json,
    detect_host_tz_name,
    format_epoch,
    log_line,
    parse_reset_time,
    parse_schedule_time,
    read_crontab,
    read_json,
)

DEFAULT_ROLLING_PROMPT = "hi"
DEFAULT_ROLLING_TIMEOUT_SECONDS = 180
DEFAULT_INTERVAL_SECONDS = 5 * 3600 + 60  # 18060s (5h 1m)
DEFAULT_MAX_RETRIES = 5
DEFAULT_RETRY_DELAY_SECONDS = 60
DEFAULT_LOG_ROTATE_BYTES = 1048576

EXTENDED_BOUNDARY_BACKOFF_SECONDS = GENERIC_RATE_LIMIT_BACKOFF_SECONDS[1:]  # (120, 300, 600)


@dataclass(frozen=True)
class ProviderSpec:
    """Provider-specific labels and hooks for the shared rolling scheduler."""

    name: str
    display_name: str
    workdir_env: str
    initial_time_env: str
    auth_command: str
    description: str
    format_success_meta: Callable[[Any, dict], str]


def parse_bool(raw: str | None, default: bool = True) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def resolve_relative_path(raw: str, base_dir: Path = SCRIPT_DIR) -> Path:
    expanded = Path(raw).expanduser()
    if expanded.is_absolute():
        return expanded
    return (base_dir / expanded).resolve()


def parse_int_env(env: dict[str, str], key: str, default: int, min_value: int) -> int:
    raw = env.get(key)
    value = default if (raw is None or raw.strip() == "") else int(raw)
    if value < min_value:
        raise ValueError(f"{key} must be >= {min_value}, got {value}")
    return value


def resolve_state_dir(
    env: dict[str, str],
    state_dir_env: str,
    block_name: str,
    base_dir: Path = SCRIPT_DIR,
) -> Path:
    raw_state_dir = (env.get(state_dir_env) or "").strip()
    if raw_state_dir:
        return resolve_relative_path(raw_state_dir, base_dir=base_dir)
    xdg_state = (env.get("XDG_STATE_HOME") or "").strip()
    state_root = Path(xdg_state).expanduser() if xdg_state else (Path.home() / ".local" / "state")
    return (state_root / "agent-warmup" / block_name).resolve()


def resolve_tz_from_env(env: dict[str, str]) -> str:
    tz_raw = (env.get("CRON_TIMEZONE") or "").strip()
    return tz_raw or detect_host_tz_name()


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes or (hours and secs):
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return "".join(parts)


def rotate_log_if_needed(log_path: Path, max_bytes: int = DEFAULT_LOG_ROTATE_BYTES) -> None:
    if log_path.is_file() and log_path.stat().st_size > max_bytes:
        backup = log_path.with_name(f"{log_path.name}.1")
        os.replace(log_path, backup)


@contextmanager
def state_lock(state_dir: Path, blocking: bool = True):
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "run.lock"
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    with open(lock_path, "a", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), flags)
        try:
            yield
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def reset_cycle_counters(state: dict) -> None:
    state["attempts_in_cycle"] = 0
    state["rate_limit_attempts"] = 0
    state["boundary_retries"] = 0
    state["transient_errors"] = 0
    state["auth_errors"] = 0


def default_state(next_epoch: float, tz_name: str, reason: str) -> dict:
    return {
        "mode": "rolling",
        "timezone": tz_name,
        "next_run_epoch": next_epoch,
        "next_run_iso": format_epoch(next_epoch, tz_name),
        "schedule_reason": reason,
        "anchor_epoch": None,
        "anchor_iso": None,
        "attempts_in_cycle": 0,
        "rate_limit_attempts": 0,
        "boundary_retries": 0,
        "transient_errors": 0,
        "auth_errors": 0,
        "total_runs": 0,
        "total_successes": 0,
        "total_limit_adjustments": 0,
        "last_attempt_epoch": None,
        "last_outcome": None,
        "last_message": None,
        "last_succeeded_at": None,
        "last_parsed_reset_utc": None,
        "last_parsed_reset_iso": None,
        "last_adjustment": None,
        "usage": None,
    }


def valid_epoch(val: object) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def load_or_init_state(
    state_path: Path,
    now_epoch: float,
    tz_name: str,
    log_path: Path | None = None,
    echo_stdout: bool = False,
) -> tuple[dict, bool]:
    """Return (state, needs_persist)."""
    if state_path.exists():
        try:
            loaded = read_json(state_path)
            if isinstance(loaded, dict) and valid_epoch(loaded.get("next_run_epoch")):
                loaded.setdefault("mode", "rolling")
                loaded["timezone"] = tz_name
                return (loaded, False)
            raise ValueError("missing or non-numeric next_run_epoch")
        except (OSError, ValueError, TypeError) as exc:
            if log_path is not None:
                log_line(
                    log_path,
                    f"WARN: state file {state_path} unreadable ({exc}); re-initializing rolling schedule to now",
                    tz_name,
                    echo_stdout=echo_stdout,
                    now_epoch=now_epoch,
                )
    return (default_state(now_epoch, tz_name, "initialized_on_run"), True)


def apply_outcome_to_state(
    outcome: Any,
    state: dict,
    now_after: float,
    config: Any,
    cron_mode: bool,
    provider: ProviderSpec,
) -> tuple[bool, list[str]]:
    """Update rolling schedule state for outcome.

    Returns (should_exit_nonzero, log_messages).
    """
    tz_name = config.tz_name
    prev_next_epoch = state.get("next_run_epoch")
    prev_next_iso = (
        format_epoch(float(prev_next_epoch), tz_name)
        if prev_next_epoch is not None
        else "unscheduled"
    )
    prev_reason = state.get("schedule_reason") or "none"

    state["last_outcome"] = outcome.kind
    state["last_message"] = outcome.message
    state["timezone"] = tz_name

    logs: list[str] = []

    if outcome.kind == "succeeded":
        reset_cycle_counters(state)
        state["total_successes"] = int(state.get("total_successes", 0)) + 1
        state["last_succeeded_at"] = format_epoch(now_after, tz_name)
        meta_desc = provider.format_success_meta(outcome, state)

        next_epoch = now_after + config.interval_seconds
        next_iso = format_epoch(next_epoch, tz_name)
        state["anchor_epoch"] = now_after
        state["anchor_iso"] = format_epoch(now_after, tz_name)
        state["next_run_epoch"] = next_epoch
        state["next_run_iso"] = next_iso
        state["schedule_reason"] = "rolling_5h"

        logs.append(f"Succeeded ({meta_desc}): {outcome.message!r}")
        logs.append(
            f"Next 5h rolling warmup scheduled for {next_iso} "
            f"(+{format_duration(config.interval_seconds)} / +{config.interval_seconds}s from completion)"
        )
        return (False, logs)

    if outcome.kind == "rate_limited":
        rl_count = int(state.get("rate_limit_attempts", 0)) + 1
        state["rate_limit_attempts"] = rl_count

        parsed = parse_reset_time(
            outcome.message,
            now_utc=datetime.fromtimestamp(now_after, tz=timezone.utc),
            default_tz=tz_name,
        )
        if parsed is not None:
            parsed_epoch = parsed.dt_utc.timestamp()
            parsed_iso = format_epoch(parsed_epoch, tz_name)
            state["last_parsed_reset_utc"] = parsed.dt_utc.isoformat()
            state["last_parsed_reset_iso"] = parsed_iso
            effective_offset = (
                config.buffer_seconds
                if parsed.is_relative
                else (config.post_reset_delay_seconds + config.buffer_seconds)
            )

            if parsed_epoch > now_after:
                state["boundary_retries"] = 0
                target_epoch = parsed_epoch + effective_offset
                target_iso = format_epoch(target_epoch, tz_name)
                wait_s = target_epoch - now_after
                window_kind = (
                    "current-window"
                    if (parsed_epoch - now_after) <= config.interval_seconds
                    else "extended-window"
                )
                state["last_adjustment"] = {
                    "at_iso": format_epoch(now_after, tz_name),
                    "window_kind": window_kind,
                    "previous_next_iso": prev_next_iso,
                    "previous_reason": prev_reason,
                    "limit_lifted_iso": parsed_iso,
                    "adjusted_next_iso": target_iso,
                    "offset_seconds": effective_offset,
                    "parsed_snippet": parsed.source_snippet,
                    "raw_message": outcome.message,
                }
                state["next_run_epoch"] = target_epoch
                state["next_run_iso"] = target_iso
                state["schedule_reason"] = "limit_lifted_adjustment"
                state["total_limit_adjustments"] = int(state.get("total_limit_adjustments", 0)) + 1

                logs.append(f"Usage limit reached ({window_kind}): {outcome.message}")
                logs.append(
                    f"SCHEDULE ADJUSTMENT: adjusted 5h interval from {prev_next_iso} "
                    f"(reason={prev_reason}) to limit-lifted time {target_iso} "
                    f"(limit_lifted={parsed_iso}, offset=+{effective_offset}s, "
                    f"wait={format_duration(wait_s)}, parsed={parsed.source_snippet!r}); "
                    f"5h cadence will re-anchor after reset run succeeds"
                )
                return (False, logs)

            # Parsed reset is <= now (boundary skew or minute rounding): progressive boundary retry.
            b_idx = int(state.get("boundary_retries", 0))
            state["boundary_retries"] = b_idx + 1
            if b_idx < len(BOUNDARY_BACKOFF_SECONDS):
                delay = BOUNDARY_BACKOFF_SECONDS[b_idx]
            else:
                ext_idx = min(
                    b_idx - len(BOUNDARY_BACKOFF_SECONDS),
                    len(EXTENDED_BOUNDARY_BACKOFF_SECONDS) - 1,
                )
                delay = EXTENDED_BOUNDARY_BACKOFF_SECONDS[ext_idx]
            target_epoch = now_after + delay
            target_iso = format_epoch(target_epoch, tz_name)
            state["next_run_epoch"] = target_epoch
            state["next_run_iso"] = target_iso
            state["schedule_reason"] = "boundary_retry"

            logs.append(
                f"Usage limit still active at reset boundary "
                f"(parsed={parsed.source_snippet!r} -> {parsed_iso} <= now): {outcome.message}"
            )
            logs.append(
                f"SCHEDULE ADJUSTMENT: boundary retry #{b_idx + 1}, shifting next attempt "
                f"from {prev_next_iso} to {target_iso} (+{delay}s)"
            )
            return (False, logs)

        base_ladder = (
            config.retry_delay_seconds,
            max(config.retry_delay_seconds, 120),
            max(config.retry_delay_seconds, 300),
            max(config.retry_delay_seconds, 600),
            max(config.retry_delay_seconds, 1800),
        )
        max_backoff = max(config.retry_delay_seconds, config.interval_seconds)
        delay = min(base_ladder[min(rl_count - 1, len(base_ladder) - 1)], max_backoff)
        target_epoch = now_after + delay
        target_iso = format_epoch(target_epoch, tz_name)
        state["next_run_epoch"] = target_epoch
        state["next_run_iso"] = target_iso
        state["schedule_reason"] = "rate_limit_backoff"

        logs.append(f"Usage limit reached without parseable reset time: {outcome.message}")
        logs.append(
            f"SCHEDULE ADJUSTMENT: unparseable reset time; backing off next attempt "
            f"from {prev_next_iso} to {target_iso} (+{delay}s, rate_limit_attempt={rl_count})"
        )
        return (False, logs)

    if outcome.kind == "transient_error":
        t_count = int(state.get("transient_errors", 0)) + 1
        state["transient_errors"] = t_count
        if t_count <= config.max_retries:
            delay = config.retry_delay_seconds
            target_epoch = now_after + delay
            target_iso = format_epoch(target_epoch, tz_name)
            state["next_run_epoch"] = target_epoch
            state["next_run_iso"] = target_iso
            state["schedule_reason"] = "transient_retry"
            logs.append(
                f"Transient error ({t_count}/{config.max_retries}); retrying at "
                f"{target_iso} (+{delay}s): {outcome.message}"
            )
            return (False, logs)

        state["transient_errors"] = 0
        state["attempts_in_cycle"] = 0
        target_epoch = now_after + config.interval_seconds
        target_iso = format_epoch(target_epoch, tz_name)
        state["next_run_epoch"] = target_epoch
        state["next_run_iso"] = target_iso
        state["schedule_reason"] = "rolling_5h_after_transient_cooldown"
        logs.append(
            f"Exceeded max transient retries ({config.max_retries}); cooling down to next "
            f"5h rolling slot {target_iso} (+{format_duration(config.interval_seconds)}): {outcome.message}"
        )
        return (not cron_mode, logs)

    if outcome.kind == "auth_error":
        a_count = int(state.get("auth_errors", 0)) + 1
        state["auth_errors"] = a_count
        if a_count <= DEFAULT_MAX_AUTH_ERRORS:
            delay = max(
                config.retry_delay_seconds,
                AUTH_BACKOFF_SECONDS[min(a_count - 1, len(AUTH_BACKOFF_SECONDS) - 1)],
            )
            target_epoch = now_after + delay
            target_iso = format_epoch(target_epoch, tz_name)
            state["next_run_epoch"] = target_epoch
            state["next_run_iso"] = target_iso
            state["schedule_reason"] = "auth_retry"
            logs.append(
                f"Auth error ({a_count}/{DEFAULT_MAX_AUTH_ERRORS}); retrying at "
                f"{target_iso} (+{delay}s): {outcome.message}"
            )
            return (False, logs)

        state["auth_errors"] = 0
        state["attempts_in_cycle"] = 0
        target_epoch = now_after + config.interval_seconds
        target_iso = format_epoch(target_epoch, tz_name)
        state["next_run_epoch"] = target_epoch
        state["next_run_iso"] = target_iso
        state["schedule_reason"] = "rolling_5h_after_auth_cooldown"
        logs.append(
            f"Auth error persists after {DEFAULT_MAX_AUTH_ERRORS} attempts (run {provider.auth_command!r}); "
            f"cooling down to next 5h rolling slot {target_iso}: {outcome.message}"
        )
        return (True, logs)

    # Fatal error: avoid spinning every minute in cron, but signal failure.
    state["attempts_in_cycle"] = 0
    target_epoch = now_after + config.interval_seconds
    target_iso = format_epoch(target_epoch, tz_name)
    state["next_run_epoch"] = target_epoch
    state["next_run_iso"] = target_iso
    state["schedule_reason"] = "fatal_cooldown"
    logs.append(
        f"Fatal error; cooling down to {target_iso} (+{format_duration(config.interval_seconds)}): "
        f"{outcome.message}"
    )
    return (True, logs)


def run_rolling(
    config: Any,
    provider: ProviderSpec,
    find_bin_fn: Callable[[str | None], str],
    get_configured_bin: Callable[[Any], str | None],
    call_invoker: Callable[[Any, Any, str], Any],
    make_fatal_outcome: Callable[[str], Any],
    invoker: Any,
    cron_mode: bool = False,
    pre_sleep_seconds: int = DEFAULT_PRE_SLEEP_SECONDS,
    inline_budget_seconds: int = 75,
    sleep_fn: Callable[[float], None] = time.sleep,
    time_fn: Callable[[], float] = time.time,
) -> int:
    state_path = config.state_dir / "state.json"
    echo_stdout = not cron_mode

    try:
        with state_lock(config.state_dir, blocking=False):
            now = time_fn()
            state, needs_persist = load_or_init_state(
                state_path,
                now_epoch=now,
                tz_name=config.tz_name,
                log_path=config.log_file,
                echo_stdout=echo_stdout,
            )
            if needs_persist:
                atomic_write_json(state_path, state)

            if cron_mode:
                next_epoch = float(state["next_run_epoch"])
                remaining = next_epoch - now
                if remaining > pre_sleep_seconds:
                    return 0
                if remaining > 0:
                    sleep_fn(remaining)

            rotate_log_if_needed(config.log_file)
            rotate_log_if_needed(config.state_dir / "cron.log")

            try:
                cli_bin = find_bin_fn(get_configured_bin(config))
                if not Path(config.workdir).is_dir():
                    raise FileNotFoundError(
                        f"{provider.workdir_env} does not exist or is not a directory: {config.workdir!r}"
                    )
            except (FileNotFoundError, NotADirectoryError) as exc:
                now_err = time_fn()
                err_outcome = make_fatal_outcome(str(exc))
                _, messages = apply_outcome_to_state(
                    outcome=err_outcome,
                    state=state,
                    now_after=now_err,
                    config=config,
                    cron_mode=cron_mode,
                    provider=provider,
                )
                atomic_write_json(state_path, state)
                for msg in messages:
                    log_line(
                        config.log_file,
                        msg,
                        config.tz_name,
                        echo_stdout=echo_stdout,
                        now_epoch=now_err,
                    )
                return 1

            trigger = "scheduled" if cron_mode else "manual"
            start_epoch = time_fn()
            scheduled_iso = state.get("next_run_iso") or format_epoch(start_epoch, config.tz_name)
            log_line(
                config.log_file,
                f"=== {provider.name} rolling warmup starting (trigger={trigger}, scheduled_for={scheduled_iso}, "
                f"reason={state.get('schedule_reason')}, interval={format_duration(config.interval_seconds)}) ===",
                config.tz_name,
                echo_stdout=echo_stdout,
                now_epoch=start_epoch,
            )

            inline_slept = 0.0
            while True:
                attempt_now = time_fn()
                state["attempts_in_cycle"] = int(state.get("attempts_in_cycle", 0)) + 1
                state["total_runs"] = int(state.get("total_runs", 0)) + 1
                state["last_attempt_epoch"] = attempt_now
                atomic_write_json(state_path, state)

                log_line(
                    config.log_file,
                    f"Attempt {state['attempts_in_cycle']} (total={state['total_runs']}): "
                    f"sending {config.prompt!r} via model={config.model}",
                    config.tz_name,
                    echo_stdout=echo_stdout,
                    now_epoch=attempt_now,
                )

                outcome = call_invoker(invoker, config, cli_bin)

                now_after = time_fn()
                should_fail, messages = apply_outcome_to_state(
                    outcome=outcome,
                    state=state,
                    now_after=now_after,
                    config=config,
                    cron_mode=cron_mode,
                    provider=provider,
                )
                atomic_write_json(state_path, state)
                for msg in messages:
                    log_line(
                        config.log_file,
                        msg,
                        config.tz_name,
                        echo_stdout=echo_stdout,
                        now_epoch=now_after,
                    )

                if outcome.kind == "succeeded":
                    log_line(
                        config.log_file,
                        f"=== {provider.name} rolling warmup succeeded ===",
                        config.tz_name,
                        echo_stdout=echo_stdout,
                        now_epoch=now_after,
                    )
                    return 0

                if should_fail:
                    log_line(
                        config.log_file,
                        f"=== {provider.name} rolling warmup finished with error ===",
                        config.tz_name,
                        echo_stdout=echo_stdout,
                        now_epoch=now_after,
                    )
                    return 1

                wait_s = float(state["next_run_epoch"]) - time_fn()
                if wait_s <= 0:
                    wait_s = 1.0
                if inline_slept + wait_s <= inline_budget_seconds:
                    sleep_fn(wait_s)
                    inline_slept += wait_s
                    continue

                log_line(
                    config.log_file,
                    f"=== {provider.name} rolling warmup rescheduled for {state['next_run_iso']} ===",
                    config.tz_name,
                    echo_stdout=echo_stdout,
                    now_epoch=now_after,
                )
                return 0
    except BlockingIOError:
        if not cron_mode:
            sys.stderr.write(f"Another {provider.display_name} warmup run is already in progress; skipping.\n")
        return 0 if cron_mode else 1


def init_state(
    config: Any,
    provider: ProviderSpec,
    at_str: str | None = None,
    force_now: bool = False,
    time_fn: Callable[[], float] = time.time,
) -> tuple[dict, str]:
    """Initialize or preserve rolling schedule state; returns (state, action_taken)."""
    state_path = config.state_dir / "state.json"

    with state_lock(config.state_dir, blocking=True):
        rotate_log_if_needed(config.state_dir / "cron.log")
        now = time_fn()
        now_utc = datetime.fromtimestamp(now, tz=timezone.utc)

        existing: dict | None = None
        if state_path.exists():
            try:
                loaded = read_json(state_path)
                if isinstance(loaded, dict) and valid_epoch(loaded.get("next_run_epoch")):
                    existing = loaded
            except (OSError, ValueError, TypeError):
                existing = None

        if at_str is not None:
            target_utc = parse_schedule_time(at_str, config.tz_name, now_utc=now_utc)
            target_epoch = target_utc.timestamp()
            state = existing if existing is not None else default_state(target_epoch, config.tz_name, "manual_init_at")
            reset_cycle_counters(state)
            state["timezone"] = config.tz_name
            state["next_run_epoch"] = target_epoch
            state["next_run_iso"] = format_epoch(target_epoch, config.tz_name)
            state["schedule_reason"] = "manual_init_at"
            atomic_write_json(state_path, state)
            log_line(
                config.log_file,
                f"Initialized rolling schedule (--at {at_str!r}): next run {state['next_run_iso']} "
                f"(interval={format_duration(config.interval_seconds)})",
                config.tz_name,
                echo_stdout=False,
                now_epoch=now,
            )
            return (state, "set_at")

        if force_now:
            state = existing if existing is not None else default_state(now, config.tz_name, "manual_init_now")
            reset_cycle_counters(state)
            state["timezone"] = config.tz_name
            state["next_run_epoch"] = now
            state["next_run_iso"] = format_epoch(now, config.tz_name)
            state["schedule_reason"] = "manual_init_now"
            atomic_write_json(state_path, state)
            log_line(
                config.log_file,
                f"Initialized rolling schedule (--now): next run {state['next_run_iso']} "
                f"(interval={format_duration(config.interval_seconds)})",
                config.tz_name,
                echo_stdout=False,
                now_epoch=now,
            )
            return (state, "set_now")

        if existing is not None and float(existing["next_run_epoch"]) > now:
            existing["timezone"] = config.tz_name
            existing["next_run_iso"] = format_epoch(float(existing["next_run_epoch"]), config.tz_name)
            atomic_write_json(state_path, existing)
            return (existing, "preserved")

        if existing is None and config.initial_time:
            target_utc = parse_schedule_time(config.initial_time, config.tz_name, now_utc=now_utc)
            target_epoch = target_utc.timestamp()
            state = default_state(target_epoch, config.tz_name, "initial_time_config")
            atomic_write_json(state_path, state)
            log_line(
                config.log_file,
                f"Initialized rolling schedule ({provider.initial_time_env}={config.initial_time!r}): "
                f"next run {state['next_run_iso']} (interval={format_duration(config.interval_seconds)})",
                config.tz_name,
                echo_stdout=False,
                now_epoch=now,
            )
            return (state, "initialized_at_config")

        state = existing if existing is not None else default_state(now, config.tz_name, "initial_immediate")
        reset_cycle_counters(state)
        state["timezone"] = config.tz_name
        state["next_run_epoch"] = now
        state["next_run_iso"] = format_epoch(now, config.tz_name)
        state["schedule_reason"] = "initial_immediate"
        atomic_write_json(state_path, state)
        log_line(
            config.log_file,
            f"Initialized rolling schedule (immediate next tick): next run {state['next_run_iso']} "
            f"(interval={format_duration(config.interval_seconds)})",
            config.tz_name,
            echo_stdout=False,
            now_epoch=now,
        )
        return (state, "initialized_now")


def set_next_run(config: Any, at_str: str, time_fn: Callable[[], float] = time.time) -> dict:
    state_path = config.state_dir / "state.json"
    with state_lock(config.state_dir, blocking=True):
        now = time_fn()
        now_utc = datetime.fromtimestamp(now, tz=timezone.utc)
        target_epoch = parse_schedule_time(at_str, config.tz_name, now_utc=now_utc).timestamp()

        state, _ = load_or_init_state(
            state_path,
            now_epoch=now,
            tz_name=config.tz_name,
            log_path=config.log_file,
            echo_stdout=True,
        )
        prev_iso = format_epoch(float(state["next_run_epoch"]), config.tz_name)
        reset_cycle_counters(state)
        state["next_run_epoch"] = target_epoch
        state["next_run_iso"] = format_epoch(target_epoch, config.tz_name)
        state["schedule_reason"] = "manual_set_next"
        state["timezone"] = config.tz_name
        atomic_write_json(state_path, state)
        log_line(
            config.log_file,
            f"SCHEDULE ADJUSTMENT (manual): changed next run from {prev_iso} to {state['next_run_iso']} (--set-next {at_str!r})",
            config.tz_name,
            echo_stdout=True,
            now_epoch=now,
        )
        return state


def get_status(config: Any, crontab_bin: str | None = None) -> dict:
    crontab_exe = crontab_bin or os.environ.get("CRONTAB_BIN") or "crontab"
    state_path = config.state_dir / "state.json"
    state = None
    state_error = None
    if state_path.exists():
        try:
            state = read_json(state_path)
        except (OSError, ValueError, TypeError) as exc:
            state_error = str(exc)

    cron_active = False
    try:
        cron_active = f"# BEGIN {config.block_name}" in read_crontab(crontab_exe).splitlines()
    except (RuntimeError, OSError):
        cron_active = False

    out = {
        "cron_installed": cron_active,
        "block_name": config.block_name,
        "timezone": config.tz_name,
        "interval_seconds": config.interval_seconds,
        "post_reset_delay_seconds": config.post_reset_delay_seconds,
        "buffer_seconds": config.buffer_seconds,
        "log_file": str(config.log_file),
        "state_dir": str(config.state_dir),
        "state": state,
    }
    if state_error is not None:
        out["state_error"] = state_error
    return out


def build_parser(provider: ProviderSpec, default_inline_budget: int = 75) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=provider.description)
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run warmup according to rolling schedule or immediately.")
    p_run.add_argument("--cron", action="store_true", help="Cron tick mode: run only when due within pre-sleep window.")
    p_run.add_argument("--pre-sleep-seconds", type=int, default=DEFAULT_PRE_SLEEP_SECONDS)
    p_run.add_argument("--inline-budget-seconds", type=int, default=default_inline_budget)

    p_init = sub.add_parser("init", help="Initialize or preserve rolling schedule state.")
    init_grp = p_init.add_mutually_exclusive_group()
    init_grp.add_argument("--at", help="Schedule first run at this timestamp/time in CRON_TIMEZONE.")
    init_grp.add_argument("--now", action="store_true", help="Force next run to immediate next cron tick.")

    p_set = sub.add_parser("set-next", help="Manually set the next scheduled run time.")
    p_set.add_argument("at", help="Target time in CRON_TIMEZONE (e.g. '03:04' or '2026-12-14T03:04:17').")

    sub.add_parser("status", help="Print rolling schedule state and cron status as JSON.")
    return parser


def run_cli(
    argv: list[str] | None,
    provider: ProviderSpec,
    config_from_env_fn: Callable[[], Any],
    run_fn: Callable[..., int],
    init_fn: Callable[..., tuple[dict, str]],
    set_next_fn: Callable[[Any, str], dict],
    status_fn: Callable[[Any], dict],
    default_inline_budget: int = 75,
) -> int:
    parser = build_parser(provider, default_inline_budget=default_inline_budget)
    args = parser.parse_args(argv)
    config = config_from_env_fn()

    if args.command == "run":
        return run_fn(
            config=config,
            cron_mode=args.cron,
            pre_sleep_seconds=args.pre_sleep_seconds,
            inline_budget_seconds=args.inline_budget_seconds,
        )
    if args.command == "init":
        state, action = init_fn(config, at_str=args.at, force_now=args.now)
        print(
            json.dumps(
                {
                    "action": action,
                    "next_run_iso": state["next_run_iso"],
                    "schedule_reason": state["schedule_reason"],
                    "interval_seconds": config.interval_seconds,
                    "state_dir": str(config.state_dir),
                    "log_file": str(config.log_file),
                },
                indent=2,
            )
        )
        return 0
    if args.command == "set-next":
        set_next_fn(config, args.at)
        return 0
    if args.command == "status":
        print(json.dumps(status_fn(config), indent=2))
        return 0
    return 2
