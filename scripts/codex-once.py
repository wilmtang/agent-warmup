#!/usr/bin/env python3
"""One-time Codex warmup runner that parses rate-limit reset times and self-cleans cron."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import sys
import time

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from codex_core import (  # noqa: E402
    AUTH_BACKOFF_SECONDS,
    BOUNDARY_BACKOFF_SECONDS,
    CodexOutcome,
    DEFAULT_APPROVAL_POLICY,
    DEFAULT_BUFFER_SECONDS,
    DEFAULT_EFFORT,
    DEFAULT_INLINE_BUDGET_SECONDS,
    DEFAULT_MAX_AUTH_ERRORS,
    DEFAULT_MAX_RATE_LIMIT_ATTEMPTS,
    DEFAULT_MAX_TRANSIENT_ERRORS,
    DEFAULT_MODEL,
    DEFAULT_POST_RESET_DELAY_SECONDS,
    DEFAULT_PRE_SLEEP_SECONDS,
    DEFAULT_PROMPT,
    DEFAULT_SANDBOX,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TZ,
    DEFAULT_WORKDIR,
    GENERIC_RATE_LIMIT_BACKOFF_SECONDS,
    TRANSIENT_BACKOFF_SECONDS,
    atomic_write_json,
    classify_codex_result,
    find_codex_bin,
    format_epoch,
    install_cron_block as _install_cron_block,
    invoke_codex,
    log_line,
    parse_reset_time,
    parse_schedule_time,
    read_crontab,
    read_json,
    remove_cron_block as _remove_cron_block,
    resolve_tz,
)

CRON_BLOCK_NAME = "codex-warmup-once"


def install_cron_block(
    script_path: Path,
    state_dir: Path,
    codex_bin: str,
    block_name: str = CRON_BLOCK_NAME,
    crontab_bin: str = "crontab",
) -> None:
    _install_cron_block(
        script_path=script_path,
        state_dir=state_dir,
        codex_bin=codex_bin,
        block_name=block_name,
        crontab_bin=crontab_bin,
    )


def remove_cron_block(block_name: str = CRON_BLOCK_NAME, crontab_bin: str = "crontab") -> bool:
    return _remove_cron_block(block_name=block_name, crontab_bin=crontab_bin)


def compute_next_schedule(
    outcome: CodexOutcome,
    state: dict,
    now_epoch: float,
    tz_name: str,
    buffer_seconds: int,
    post_reset_delay_seconds: int = 0,
) -> tuple[str, float, str]:
    """Return (action: 'retry'|'fail', next_epoch, reason)."""
    if outcome.kind == "rate_limited":
        rl_count = int(state.get("rate_limit_attempts", 0)) + 1
        state["rate_limit_attempts"] = rl_count
        if rl_count > int(state.get("max_rate_limit_attempts", DEFAULT_MAX_RATE_LIMIT_ATTEMPTS)):
            return ("fail", 0.0, f"Exceeded max rate-limit attempts ({rl_count})")

        parsed = parse_reset_time(
            outcome.message,
            now_utc=datetime.fromtimestamp(now_epoch, tz=timezone.utc),
            default_tz=tz_name,
        )
        if parsed is not None:
            parsed_epoch = parsed.dt_utc.timestamp()
            state["last_parsed_reset_utc"] = parsed.dt_utc.isoformat()
            effective_offset = buffer_seconds if parsed.is_relative else (post_reset_delay_seconds + buffer_seconds)
            if parsed_epoch > now_epoch:
                state["boundary_retries"] = 0
                target_epoch = parsed_epoch + effective_offset
                return (
                    "retry",
                    target_epoch,
                    f"Usage limited; parsed reset {parsed.source_snippet!r} -> scheduled {format_epoch(target_epoch, tz_name)}",
                )

            # Parsed reset is <= now (boundary lag or rounded display time): short progressive backoff.
            b_idx = int(state.get("boundary_retries", 0))
            delay = BOUNDARY_BACKOFF_SECONDS[min(b_idx, len(BOUNDARY_BACKOFF_SECONDS) - 1)]
            state["boundary_retries"] = b_idx + 1
            target_epoch = now_epoch + delay
            return (
                "retry",
                target_epoch,
                f"Usage limited at reset boundary ({parsed.source_snippet!r}); retrying in {delay}s",
            )

        idx = min(rl_count - 1, len(GENERIC_RATE_LIMIT_BACKOFF_SECONDS) - 1)
        delay = GENERIC_RATE_LIMIT_BACKOFF_SECONDS[idx]
        target_epoch = now_epoch + delay
        return (
            "retry",
            target_epoch,
            f"Usage limited without parseable reset time; retrying in {delay}s ({outcome.message})",
        )

    if outcome.kind == "transient_error":
        t_count = int(state.get("transient_errors", 0)) + 1
        state["transient_errors"] = t_count
        max_t = int(state.get("max_transient_errors", DEFAULT_MAX_TRANSIENT_ERRORS))
        if t_count > max_t:
            return ("fail", 0.0, f"Exceeded max transient errors ({t_count}): {outcome.message}")
        delay = TRANSIENT_BACKOFF_SECONDS[min(t_count - 1, len(TRANSIENT_BACKOFF_SECONDS) - 1)]
        return ("retry", now_epoch + delay, f"Transient error ({t_count}/{max_t}); retrying in {delay}s: {outcome.message}")

    if outcome.kind == "auth_error":
        a_count = int(state.get("auth_errors", 0)) + 1
        state["auth_errors"] = a_count
        max_a = int(state.get("max_auth_errors", DEFAULT_MAX_AUTH_ERRORS))
        if a_count > max_a:
            return ("fail", 0.0, f"Auth error after {a_count} attempts: {outcome.message}")
        delay = AUTH_BACKOFF_SECONDS[min(a_count - 1, len(AUTH_BACKOFF_SECONDS) - 1)]
        return ("retry", now_epoch + delay, f"Auth error ({a_count}/{max_a}); retrying in {delay}s: {outcome.message}")

    return ("fail", 0.0, f"Fatal error: {outcome.message}")


def run_once(
    state_dir: Path,
    crontab_bin: str = "crontab",
    block_name: str = CRON_BLOCK_NAME,
    pre_sleep_seconds: int = DEFAULT_PRE_SLEEP_SECONDS,
    inline_budget_seconds: int = DEFAULT_INLINE_BUDGET_SECONDS,
    invoker=invoke_codex,
    sleep_fn=time.sleep,
    time_fn=time.time,
) -> int:
    state_path = state_dir / "state.json"
    log_path = state_dir / "codex-once.log"
    lock_path = state_dir / "run.lock"
    state_dir.mkdir(parents=True, exist_ok=True)

    with open(lock_path, "a", encoding="utf-8") as lock_f:
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0

        if not state_path.exists():
            return 0

        state = read_json(state_path)
        tz_name = state.get("timezone", DEFAULT_TZ)
        if state.get("status") != "pending":
            remove_cron_block(block_name=block_name, crontab_bin=crontab_bin)
            return 0

        next_epoch = float(state["next_run_epoch"])
        now = time_fn()
        remaining = next_epoch - now
        if remaining > pre_sleep_seconds:
            return 0

        if remaining > 0:
            sleep_fn(remaining)

        inline_slept = 0.0
        codex_bin = find_codex_bin(state.get("codex_bin"))
        while True:
            now = time_fn()
            state["attempts"] = int(state.get("attempts", 0)) + 1
            state["last_attempt_epoch"] = now
            atomic_write_json(state_path, state)

            log_line(
                log_path,
                f"Attempt {state['attempts']}: sending {state['prompt']!r} via model={state['model']}",
                tz_name,
            )
            outcome = invoker(
                codex_bin=codex_bin,
                model=state["model"],
                prompt=state["prompt"],
                effort=state["effort"],
                workdir=state["workdir"],
                tz_name=tz_name,
                timeout_seconds=int(state.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)),
                sandbox=state.get("sandbox", DEFAULT_SANDBOX),
                approval_policy=state.get("approval_policy", DEFAULT_APPROVAL_POLICY),
            )

            now_after = time_fn()
            state["last_outcome"] = outcome.kind
            state["last_message"] = outcome.message

            if outcome.kind == "succeeded":
                state["status"] = "succeeded"
                state["succeeded_at"] = format_epoch(now_after, tz_name)
                state["usage"] = outcome.usage
                atomic_write_json(state_path, state)
                log_line(log_path, f"Succeeded (usage={outcome.usage}): {outcome.message!r}", tz_name)
                remove_cron_block(block_name=block_name, crontab_bin=crontab_bin)
                return 0

            action, next_target, reason = compute_next_schedule(
                outcome=outcome,
                state=state,
                now_epoch=now_after,
                tz_name=tz_name,
                buffer_seconds=int(state.get("buffer_seconds", DEFAULT_BUFFER_SECONDS)),
                post_reset_delay_seconds=int(state.get("post_reset_delay_seconds", 0)),
            )
            if action == "fail":
                state["status"] = "failed"
                state["failed_at"] = format_epoch(now_after, tz_name)
                atomic_write_json(state_path, state)
                log_line(log_path, f"Aborted: {reason}", tz_name)
                remove_cron_block(block_name=block_name, crontab_bin=crontab_bin)
                return 1

            state["next_run_epoch"] = next_target
            state["next_run_iso"] = format_epoch(next_target, tz_name)
            atomic_write_json(state_path, state)
            log_line(log_path, reason, tz_name)

            wait_s = next_target - time_fn()
            if wait_s <= 0:
                wait_s = 1.0
            if inline_slept + wait_s <= inline_budget_seconds:
                sleep_fn(wait_s)
                inline_slept += wait_s
                continue

            return 0


def cmd_schedule(args: argparse.Namespace, crontab_bin: str = "crontab") -> int:
    state_dir = Path(args.state_dir).expanduser().resolve()
    codex_bin = find_codex_bin(args.codex_bin)
    post_reset_delay = (
        args.post_reset_delay_seconds
        if args.post_reset_delay_seconds is not None
        else (DEFAULT_POST_RESET_DELAY_SECONDS if args.from_probe else 0)
    )

    reset_utc: datetime | None = None
    if args.from_probe:
        now_utc = datetime.now(timezone.utc)
        outcome = invoke_codex(
            codex_bin=codex_bin,
            model=args.model,
            prompt=args.prompt,
            effort=args.effort,
            workdir=args.workdir,
            tz_name=args.tz,
            timeout_seconds=args.timeout_seconds,
            sandbox=args.sandbox,
            approval_policy=args.approval_policy,
        )
        if outcome.kind != "rate_limited":
            raise RuntimeError(f"--from-probe expected rate_limited outcome, got {outcome.kind!r}: {outcome.message}")
        parsed = parse_reset_time(outcome.message, now_utc=now_utc, default_tz=args.tz)
        if parsed is None:
            raise RuntimeError(f"--from-probe could not parse reset time from: {outcome.message!r}")
        reset_utc = parsed.dt_utc
        target_utc = reset_utc + timedelta(seconds=post_reset_delay)
    else:
        target_utc = parse_schedule_time(args.at, args.tz)
        if post_reset_delay:
            reset_utc = target_utc
            target_utc = reset_utc + timedelta(seconds=post_reset_delay)

    next_epoch = target_utc.timestamp() + args.buffer_seconds

    state = {
        "status": "pending",
        "timezone": args.tz,
        "reset_timestamp_iso": format_epoch(reset_utc.timestamp(), args.tz) if reset_utc else None,
        "scheduled_for_iso": format_epoch(target_utc.timestamp(), args.tz),
        "next_run_epoch": next_epoch,
        "next_run_iso": format_epoch(next_epoch, args.tz),
        "buffer_seconds": args.buffer_seconds,
        "post_reset_delay_seconds": post_reset_delay,
        "model": args.model,
        "prompt": args.prompt,
        "effort": args.effort,
        "workdir": args.workdir,
        "sandbox": args.sandbox,
        "approval_policy": args.approval_policy,
        "codex_bin": codex_bin,
        "timeout_seconds": args.timeout_seconds,
        "attempts": 0,
        "rate_limit_attempts": 0,
        "boundary_retries": 0,
        "transient_errors": 0,
        "auth_errors": 0,
        "max_rate_limit_attempts": args.max_rate_limit_attempts,
        "max_transient_errors": args.max_transient_errors,
        "max_auth_errors": args.max_auth_errors,
    }
    atomic_write_json(state_dir / "state.json", state)
    install_cron_block(
        script_path=Path(__file__).resolve(),
        state_dir=state_dir,
        codex_bin=codex_bin,
        block_name=args.block_name,
        crontab_bin=crontab_bin,
    )
    log_line(
        state_dir / "codex-once.log",
        f"Scheduled one-time Codex warmup for {state['next_run_iso']} (model={args.model}, prompt={args.prompt!r})",
        args.tz,
    )
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    codex_bin = find_codex_bin(args.codex_bin)
    now_utc = datetime.now(timezone.utc)
    outcome = invoke_codex(
        codex_bin=codex_bin,
        model=args.model,
        prompt=args.prompt,
        effort=args.effort,
        workdir=args.workdir,
        tz_name=args.tz,
        timeout_seconds=args.timeout_seconds,
        sandbox=args.sandbox,
        approval_policy=args.approval_policy,
    )
    parsed = parse_reset_time(outcome.message, now_utc=now_utc, default_tz=args.tz) if outcome.kind == "rate_limited" else None
    report = {
        "outcome_kind": outcome.kind,
        "api_error_status": outcome.api_error_status,
        "message": outcome.message,
        "usage": outcome.usage,
        "parsed_reset_utc": parsed.dt_utc.isoformat() if parsed else None,
        "parsed_reset_local": parsed.dt_utc.astimezone(resolve_tz(args.tz)).isoformat() if parsed else None,
        "parsed_snippet": parsed.source_snippet if parsed else None,
    }
    print(json.dumps(report, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).expanduser().resolve()
    state_path = state_dir / "state.json"
    if not state_path.exists():
        print(f"No state found at {state_path}")
        return 1
    state = read_json(state_path)
    cron_active = False
    try:
        cron_active = f"# BEGIN {args.block_name}" in read_crontab(os.environ.get("CRONTAB_BIN") or "crontab").splitlines()
    except (RuntimeError, OSError):
        cron_active = False
    print(json.dumps({"cron_installed": cron_active, "state": state}, indent=2))
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).expanduser().resolve()
    state_path = state_dir / "state.json"
    if state_path.exists():
        state = read_json(state_path)
        state["status"] = "cancelled"
        atomic_write_json(state_path, state)
    removed = remove_cron_block(block_name=args.block_name)
    print(f"Cancelled (cron_removed={removed})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    default_state = str(Path.home() / ".local" / "state" / "codex-once")
    parser = argparse.ArgumentParser(description="One-time Codex warmup runner with reset-time awareness.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sched = sub.add_parser("schedule", help="Schedule a one-time run via cron.")
    sched_group = p_sched.add_mutually_exclusive_group(required=True)
    sched_group.add_argument("--at", help="Target time in --tz (e.g. '2026-11-15T18:37' or '18:37').")
    sched_group.add_argument("--from-probe", action="store_true", help="Probe Codex now and schedule relative to parsed reset time.")
    p_sched.add_argument("--tz", default=DEFAULT_TZ)
    p_sched.add_argument("--model", default=DEFAULT_MODEL)
    p_sched.add_argument("--prompt", default=DEFAULT_PROMPT)
    p_sched.add_argument("--effort", default=DEFAULT_EFFORT)
    p_sched.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_sched.add_argument("--sandbox", default=DEFAULT_SANDBOX)
    p_sched.add_argument("--approval-policy", default=DEFAULT_APPROVAL_POLICY)
    p_sched.add_argument("--codex-bin", default=None)
    p_sched.add_argument("--state-dir", default=default_state)
    p_sched.add_argument("--block-name", default=CRON_BLOCK_NAME)
    p_sched.add_argument(
        "--post-reset-delay-seconds",
        type=int,
        default=None,
        help="Additional delay in seconds after reset timestamp (defaults to 60 with --from-probe, 0 with --at).",
    )
    p_sched.add_argument("--buffer-seconds", type=int, default=DEFAULT_BUFFER_SECONDS)
    p_sched.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    p_sched.add_argument("--max-rate-limit-attempts", type=int, default=DEFAULT_MAX_RATE_LIMIT_ATTEMPTS)
    p_sched.add_argument("--max-transient-errors", type=int, default=DEFAULT_MAX_TRANSIENT_ERRORS)
    p_sched.add_argument("--max-auth-errors", type=int, default=DEFAULT_MAX_AUTH_ERRORS)

    p_run = sub.add_parser("run", help="Execute pending run if scheduled time has arrived.")
    p_run.add_argument("--state-dir", default=default_state)
    p_run.add_argument("--block-name", default=CRON_BLOCK_NAME)

    p_probe = sub.add_parser("probe", help="Run a one-off probe and report parsed reset time without modifying state.")
    p_probe.add_argument("--tz", default=DEFAULT_TZ)
    p_probe.add_argument("--model", default=DEFAULT_MODEL)
    p_probe.add_argument("--prompt", default=DEFAULT_PROMPT)
    p_probe.add_argument("--effort", default=DEFAULT_EFFORT)
    p_probe.add_argument("--workdir", default=DEFAULT_WORKDIR)
    p_probe.add_argument("--sandbox", default=DEFAULT_SANDBOX)
    p_probe.add_argument("--approval-policy", default=DEFAULT_APPROVAL_POLICY)
    p_probe.add_argument("--codex-bin", default=None)
    p_probe.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)

    p_status = sub.add_parser("status", help="Show current state and cron status.")
    p_status.add_argument("--state-dir", default=default_state)
    p_status.add_argument("--block-name", default=CRON_BLOCK_NAME)

    p_cancel = sub.add_parser("cancel", help="Cancel pending run and remove cron block.")
    p_cancel.add_argument("--state-dir", default=default_state)
    p_cancel.add_argument("--block-name", default=CRON_BLOCK_NAME)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "schedule":
        return cmd_schedule(args)
    if args.command == "run":
        return run_once(Path(args.state_dir).expanduser().resolve(), block_name=args.block_name)
    if args.command == "probe":
        return cmd_probe(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "cancel":
        return cmd_cancel(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
