#!/usr/bin/env python3
"""Rolling 5-hour Codex warmup scheduler with rate-limit reset adjustment."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sys
import time

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from codex_core import (  # noqa: E402
    CodexOutcome,
    DEFAULT_APPROVAL_POLICY,
    DEFAULT_BUFFER_SECONDS,
    DEFAULT_EFFORT,
    DEFAULT_INLINE_BUDGET_SECONDS,
    DEFAULT_MODEL,
    DEFAULT_POST_RESET_DELAY_SECONDS,
    DEFAULT_PRE_SLEEP_SECONDS,
    DEFAULT_SANDBOX,
    find_codex_bin,
    invoke_codex,
)
from rolling_core import (  # noqa: E402
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_LOG_ROTATE_BYTES,  # noqa: F401
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_DELAY_SECONDS,
    DEFAULT_ROLLING_PROMPT,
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

DEFAULT_BLOCK_NAME = "codex-warmup"
DEFAULT_CODEX_TIMEOUT_SECONDS = 300


def _format_codex_success(outcome: CodexOutcome, state: dict) -> str:
    state["usage"] = outcome.usage
    return f"usage={outcome.usage}"


CODEX_PROVIDER = ProviderSpec(
    name="codex",
    display_name="Codex",
    workdir_env="CODEX_WORKDIR",
    initial_time_env="CODEX_INITIAL_TIME",
    auth_command="codex login",
    description="Rolling 5h Codex warmup scheduler.",
    format_success_meta=_format_codex_success,
)


@dataclass(frozen=True)
class WarmupConfig:
    model: str = DEFAULT_MODEL
    prompt: str = DEFAULT_ROLLING_PROMPT
    effort: str = DEFAULT_EFFORT
    workdir: str = str(SCRIPT_DIR.parent)
    approval_policy: str = DEFAULT_APPROVAL_POLICY
    sandbox: str = DEFAULT_SANDBOX
    ephemeral: bool = True
    ignore_user_config: bool = True
    ignore_rules: bool = True
    skip_git_repo_check: bool = True
    log_file: Path = SCRIPT_DIR / "warmup.log"
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    post_reset_delay_seconds: int = DEFAULT_POST_RESET_DELAY_SECONDS
    buffer_seconds: int = DEFAULT_BUFFER_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_delay_seconds: int = DEFAULT_RETRY_DELAY_SECONDS
    timeout_seconds: int = DEFAULT_CODEX_TIMEOUT_SECONDS
    tz_name: str = ""
    block_name: str = DEFAULT_BLOCK_NAME
    state_dir: Path = Path.home() / ".local" / "state" / "agent-warmup" / DEFAULT_BLOCK_NAME
    codex_bin: str | None = None
    initial_time: str = ""


def config_from_env(environ: dict[str, str] | None = None) -> WarmupConfig:
    env = environ if environ is not None else os.environ
    block_name = (env.get("CRON_BLOCK_NAME") or DEFAULT_BLOCK_NAME).strip() or DEFAULT_BLOCK_NAME
    tz_name = resolve_tz_from_env(env)
    state_dir = resolve_state_dir(env, "CODEX_STATE_DIR", block_name, base_dir=SCRIPT_DIR)
    raw_log_file = (env.get("CODEX_LOG_FILE") or "warmup.log").strip()
    raw_workdir = (env.get("CODEX_WORKDIR") or "..").strip()

    return WarmupConfig(
        model=(env.get("CODEX_MODEL") or DEFAULT_MODEL).strip(),
        prompt=(env.get("CODEX_PROMPT") or DEFAULT_ROLLING_PROMPT),
        effort=(env.get("CODEX_REASONING_EFFORT") or DEFAULT_EFFORT).strip(),
        workdir=str(resolve_relative_path(raw_workdir, base_dir=SCRIPT_DIR)),
        approval_policy=(env.get("CODEX_APPROVAL_POLICY") or DEFAULT_APPROVAL_POLICY).strip(),
        sandbox=(env.get("CODEX_SANDBOX") or DEFAULT_SANDBOX).strip(),
        ephemeral=parse_bool(env.get("CODEX_EPHEMERAL"), True),
        ignore_user_config=parse_bool(env.get("CODEX_IGNORE_USER_CONFIG"), True),
        ignore_rules=parse_bool(env.get("CODEX_IGNORE_RULES"), True),
        skip_git_repo_check=parse_bool(env.get("CODEX_SKIP_GIT_REPO_CHECK"), True),
        log_file=resolve_relative_path(raw_log_file, base_dir=SCRIPT_DIR),
        interval_seconds=parse_int_env(env, "CODEX_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 1),
        post_reset_delay_seconds=parse_int_env(env, "CODEX_POST_RESET_DELAY_SECONDS", DEFAULT_POST_RESET_DELAY_SECONDS, 0),
        buffer_seconds=parse_int_env(env, "CODEX_BUFFER_SECONDS", DEFAULT_BUFFER_SECONDS, 0),
        max_retries=parse_int_env(env, "CODEX_MAX_RETRIES", DEFAULT_MAX_RETRIES, 0),
        retry_delay_seconds=parse_int_env(env, "CODEX_RETRY_DELAY_SECONDS", DEFAULT_RETRY_DELAY_SECONDS, 1),
        timeout_seconds=parse_int_env(env, "CODEX_ATTEMPT_TIMEOUT_SECONDS", DEFAULT_CODEX_TIMEOUT_SECONDS, 1),
        tz_name=tz_name,
        block_name=block_name,
        state_dir=state_dir,
        codex_bin=(env.get("CODEX_BIN") or "").strip() or None,
        initial_time=(env.get("CODEX_INITIAL_TIME") or "").strip(),
    )


def apply_outcome_to_state(
    outcome: CodexOutcome,
    state: dict,
    now_after: float,
    config: WarmupConfig,
    cron_mode: bool,
) -> tuple[bool, list[str]]:
    return _apply_outcome_to_state(
        outcome=outcome,
        state=state,
        now_after=now_after,
        config=config,
        cron_mode=cron_mode,
        provider=CODEX_PROVIDER,
    )


def _call_codex_invoker(invoker, config: WarmupConfig, codex_bin: str) -> CodexOutcome:
    return invoker(
        codex_bin=codex_bin,
        model=config.model,
        prompt=config.prompt,
        effort=config.effort,
        workdir=config.workdir,
        tz_name=config.tz_name,
        timeout_seconds=config.timeout_seconds,
        sandbox=config.sandbox,
        approval_policy=config.approval_policy,
        skip_git_repo_check=config.skip_git_repo_check,
        ephemeral=config.ephemeral,
        ignore_user_config=config.ignore_user_config,
        ignore_rules=config.ignore_rules,
    )


def run_rolling(
    config: WarmupConfig,
    cron_mode: bool = False,
    pre_sleep_seconds: int = DEFAULT_PRE_SLEEP_SECONDS,
    inline_budget_seconds: int = DEFAULT_INLINE_BUDGET_SECONDS,
    invoker=invoke_codex,
    sleep_fn=time.sleep,
    time_fn=time.time,
) -> int:
    return _run_rolling(
        config=config,
        provider=CODEX_PROVIDER,
        find_bin_fn=lambda explicit: find_codex_bin(explicit, base_dir=SCRIPT_DIR),
        get_configured_bin=lambda cfg: cfg.codex_bin,
        call_invoker=_call_codex_invoker,
        make_fatal_outcome=lambda msg: CodexOutcome(kind="fatal_error", message=msg),
        invoker=invoker,
        cron_mode=cron_mode,
        pre_sleep_seconds=pre_sleep_seconds,
        inline_budget_seconds=inline_budget_seconds,
        sleep_fn=sleep_fn,
        time_fn=time_fn,
    )


def init_state(
    config: WarmupConfig,
    at_str: str | None = None,
    force_now: bool = False,
    time_fn=time.time,
) -> tuple[dict, str]:
    return _init_state(
        config=config,
        provider=CODEX_PROVIDER,
        at_str=at_str,
        force_now=force_now,
        time_fn=time_fn,
    )


def build_parser():
    return _build_parser(CODEX_PROVIDER, default_inline_budget=DEFAULT_INLINE_BUDGET_SECONDS)


def main(argv: list[str] | None = None) -> int:
    return run_cli(
        argv=argv,
        provider=CODEX_PROVIDER,
        config_from_env_fn=config_from_env,
        run_fn=run_rolling,
        init_fn=init_state,
        set_next_fn=set_next_run,
        status_fn=get_status,
        default_inline_budget=DEFAULT_INLINE_BUDGET_SECONDS,
    )


if __name__ == "__main__":
    raise SystemExit(main())
