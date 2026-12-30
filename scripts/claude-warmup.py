#!/usr/bin/env python3
"""Rolling 5-hour Claude warmup scheduler with rate-limit reset adjustment."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sys
import time

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from claude_core import (  # noqa: E402
    ClaudeOutcome,
    DEFAULT_BUFFER_SECONDS,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CLAUDE_PERMISSION_MODE,
    DEFAULT_EFFORT,
    DEFAULT_INLINE_BUDGET_SECONDS,
    DEFAULT_POST_RESET_DELAY_SECONDS,
    DEFAULT_PRE_SLEEP_SECONDS,
    find_claude_bin,
    invoke_claude,
)
from rolling_core import (  # noqa: E402
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_LOG_ROTATE_BYTES,  # noqa: F401
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_DELAY_SECONDS,
    DEFAULT_ROLLING_PROMPT,
    DEFAULT_ROLLING_TIMEOUT_SECONDS,
    ProviderSpec,
    apply_outcome_to_state as _apply_outcome_to_state,
    build_parser as _build_parser,
    default_state,  # noqa: F401
    get_status,  # noqa: F401
    init_state as _init_state,
    load_or_init_state,  # noqa: F401
    parse_bool,
    parse_int_env,
    resolve_relative_path,
    resolve_state_dir,
    resolve_tz_from_env,
    run_cli,
    run_rolling as _run_rolling,
    set_next_run,  # noqa: F401
    valid_epoch as _valid_epoch,  # noqa: F401
)

DEFAULT_BLOCK_NAME = "claude-warmup"


def _format_claude_success(outcome: ClaudeOutcome, state: dict) -> str:
    state["usage"] = outcome.usage
    state["cost_usd"] = outcome.cost_usd
    parts: list[str] = []
    if outcome.cost_usd is not None:
        parts.append(f"cost={outcome.cost_usd}")
    if isinstance(outcome.usage, dict):
        summary = {
            k: outcome.usage[k]
            for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            if k in outcome.usage
        }
        parts.append(f"usage={summary or outcome.usage}")
    elif not parts:
        parts.append("usage=None")
    return ", ".join(parts)


CLAUDE_PROVIDER = ProviderSpec(
    name="claude",
    display_name="Claude",
    workdir_env="CLAUDE_WORKDIR",
    initial_time_env="CLAUDE_INITIAL_TIME",
    auth_command="claude auth login",
    description="Rolling 5h Claude warmup scheduler.",
    format_success_meta=_format_claude_success,
)


@dataclass(frozen=True)
class ClaudeWarmupConfig:
    model: str = DEFAULT_CLAUDE_MODEL
    prompt: str = DEFAULT_ROLLING_PROMPT
    effort: str = DEFAULT_EFFORT
    workdir: str = str(SCRIPT_DIR.parent)
    permission_mode: str = DEFAULT_CLAUDE_PERMISSION_MODE
    disable_tools: bool = True
    ephemeral: bool = True
    safe_mode: bool = True
    disable_slash_commands: bool = True
    log_file: Path = SCRIPT_DIR / "claude-warmup.log"
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    post_reset_delay_seconds: int = DEFAULT_POST_RESET_DELAY_SECONDS
    buffer_seconds: int = DEFAULT_BUFFER_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_delay_seconds: int = DEFAULT_RETRY_DELAY_SECONDS
    timeout_seconds: int = DEFAULT_ROLLING_TIMEOUT_SECONDS
    tz_name: str = ""
    block_name: str = DEFAULT_BLOCK_NAME
    state_dir: Path = Path.home() / ".local" / "state" / "agent-warmup" / DEFAULT_BLOCK_NAME
    claude_bin: str | None = None
    initial_time: str = ""


def config_from_env(environ: dict[str, str] | None = None) -> ClaudeWarmupConfig:
    env = environ if environ is not None else os.environ
    block_name = (env.get("CRON_BLOCK_NAME") or DEFAULT_BLOCK_NAME).strip() or DEFAULT_BLOCK_NAME
    tz_name = resolve_tz_from_env(env)
    state_dir = resolve_state_dir(env, "CLAUDE_STATE_DIR", block_name, base_dir=SCRIPT_DIR)
    raw_log_file = (env.get("CLAUDE_LOG_FILE") or "claude-warmup.log").strip()
    raw_workdir = (env.get("CLAUDE_WORKDIR") or "..").strip()

    return ClaudeWarmupConfig(
        model=(env.get("CLAUDE_MODEL") or DEFAULT_CLAUDE_MODEL).strip(),
        prompt=(env.get("CLAUDE_PROMPT") or DEFAULT_ROLLING_PROMPT),
        effort=(env.get("CLAUDE_EFFORT") or DEFAULT_EFFORT).strip(),
        workdir=str(resolve_relative_path(raw_workdir, base_dir=SCRIPT_DIR)),
        permission_mode=(env.get("CLAUDE_PERMISSION_MODE") or DEFAULT_CLAUDE_PERMISSION_MODE).strip(),
        disable_tools=parse_bool(env.get("CLAUDE_DISABLE_TOOLS"), True),
        ephemeral=parse_bool(env.get("CLAUDE_EPHEMERAL"), True),
        safe_mode=parse_bool(env.get("CLAUDE_SAFE_MODE"), True),
        disable_slash_commands=parse_bool(env.get("CLAUDE_DISABLE_SLASH_COMMANDS"), True),
        log_file=resolve_relative_path(raw_log_file, base_dir=SCRIPT_DIR),
        interval_seconds=parse_int_env(env, "CLAUDE_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 1),
        post_reset_delay_seconds=parse_int_env(env, "CLAUDE_POST_RESET_DELAY_SECONDS", DEFAULT_POST_RESET_DELAY_SECONDS, 0),
        buffer_seconds=parse_int_env(env, "CLAUDE_BUFFER_SECONDS", DEFAULT_BUFFER_SECONDS, 0),
        max_retries=parse_int_env(env, "CLAUDE_MAX_RETRIES", DEFAULT_MAX_RETRIES, 0),
        retry_delay_seconds=parse_int_env(env, "CLAUDE_RETRY_DELAY_SECONDS", DEFAULT_RETRY_DELAY_SECONDS, 1),
        timeout_seconds=parse_int_env(env, "CLAUDE_ATTEMPT_TIMEOUT_SECONDS", DEFAULT_ROLLING_TIMEOUT_SECONDS, 1),
        tz_name=tz_name,
        block_name=block_name,
        state_dir=state_dir,
        claude_bin=(env.get("CLAUDE_BIN") or "").strip() or None,
        initial_time=(env.get("CLAUDE_INITIAL_TIME") or "").strip(),
    )


def apply_outcome_to_state(
    outcome: ClaudeOutcome,
    state: dict,
    now_after: float,
    config: ClaudeWarmupConfig,
    cron_mode: bool,
) -> tuple[bool, list[str]]:
    return _apply_outcome_to_state(
        outcome=outcome,
        state=state,
        now_after=now_after,
        config=config,
        cron_mode=cron_mode,
        provider=CLAUDE_PROVIDER,
    )


def _call_claude_invoker(invoker, config: ClaudeWarmupConfig, claude_bin: str) -> ClaudeOutcome:
    return invoker(
        claude_bin=claude_bin,
        model=config.model,
        prompt=config.prompt,
        effort=config.effort,
        workdir=config.workdir,
        tz_name=config.tz_name,
        timeout_seconds=config.timeout_seconds,
        permission_mode=config.permission_mode,
        disable_tools=config.disable_tools,
        ephemeral=config.ephemeral,
        safe_mode=config.safe_mode,
        disable_slash_commands=config.disable_slash_commands,
    )


def run_rolling(
    config: ClaudeWarmupConfig,
    cron_mode: bool = False,
    pre_sleep_seconds: int = DEFAULT_PRE_SLEEP_SECONDS,
    inline_budget_seconds: int = DEFAULT_INLINE_BUDGET_SECONDS,
    invoker=invoke_claude,
    sleep_fn=time.sleep,
    time_fn=time.time,
) -> int:
    return _run_rolling(
        config=config,
        provider=CLAUDE_PROVIDER,
        find_bin_fn=lambda explicit: find_claude_bin(explicit, base_dir=SCRIPT_DIR),
        get_configured_bin=lambda cfg: cfg.claude_bin,
        call_invoker=_call_claude_invoker,
        make_fatal_outcome=lambda msg: ClaudeOutcome(kind="fatal_error", message=msg),
        invoker=invoker,
        cron_mode=cron_mode,
        pre_sleep_seconds=pre_sleep_seconds,
        inline_budget_seconds=inline_budget_seconds,
        sleep_fn=sleep_fn,
        time_fn=time_fn,
    )


def init_state(
    config: ClaudeWarmupConfig,
    at_str: str | None = None,
    force_now: bool = False,
    time_fn=time.time,
) -> tuple[dict, str]:
    return _init_state(
        config=config,
        provider=CLAUDE_PROVIDER,
        at_str=at_str,
        force_now=force_now,
        time_fn=time_fn,
    )


def build_parser():
    return _build_parser(CLAUDE_PROVIDER, default_inline_budget=DEFAULT_INLINE_BUDGET_SECONDS)


def main(argv: list[str] | None = None) -> int:
    return run_cli(
        argv=argv,
        provider=CLAUDE_PROVIDER,
        config_from_env_fn=config_from_env,
        run_fn=run_rolling,
        init_fn=init_state,
        set_next_fn=set_next_run,
        status_fn=get_status,
        default_inline_budget=DEFAULT_INLINE_BUDGET_SECONDS,
    )


if __name__ == "__main__":
    raise SystemExit(main())
