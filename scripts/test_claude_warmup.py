#!/usr/bin/env python3
"""Unit and integration tests for scripts/claude-warmup.py, claude-warmup.sh, and install-claude-cron.sh."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from zoneinfo import ZoneInfo


SCRIPTS_DIR = Path(__file__).resolve().parent
WARMUP_PY = SCRIPTS_DIR / "claude-warmup.py"
WARMUP_SH = SCRIPTS_DIR / "claude-warmup.sh"
INSTALL_SH = SCRIPTS_DIR / "install-claude-cron.sh"

SPEC = importlib.util.spec_from_file_location("claude_warmup", WARMUP_PY)
assert SPEC is not None and SPEC.loader is not None
claude_warmup = importlib.util.module_from_spec(SPEC)
sys.modules["claude_warmup"] = claude_warmup
SPEC.loader.exec_module(claude_warmup)

sys.path.insert(0, str(SCRIPTS_DIR))
import claude_core  # noqa: E402
import codex_core  # noqa: E402


LA_TZ = ZoneInfo("America/Los_Angeles")


class FakeClock:
    def __init__(self, start_epoch: float):
        self.now = float(start_epoch)
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_fake_crontab(tmp_dir: Path, initial_text: str) -> tuple[Path, Path]:
    store = tmp_dir / "crontab.txt"
    if initial_text:
        store.write_text(initial_text, encoding="utf-8")
    bin_path = tmp_dir / "crontab"
    bin_path.write_text(
        f"""#!/usr/bin/env python3
import sys
from pathlib import Path

store = Path({str(store)!r})
if sys.argv[1:] == ["-l"]:
    if not store.exists():
        sys.stderr.write("no crontab for testuser\\n")
        sys.exit(1)
    sys.stdout.write(store.read_text(encoding="utf-8"))
    sys.exit(0)
if sys.argv[1:] == ["-"]:
    data = sys.stdin.read()
    if data == "":
        if store.exists():
            store.unlink()
    else:
        store.write_text(data, encoding="utf-8")
    sys.exit(0)
sys.stderr.write(f"unexpected args: {{sys.argv[1:]}}\\n")
sys.exit(2)
""",
        encoding="utf-8",
    )
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR)
    return bin_path, store


class ClaudeParseAndClassifyTests(unittest.TestCase):
    def test_claude_rate_limit_messages_and_usage_extraction(self):
        now_dec = datetime(2026, 12, 1, 15, 0, 0, tzinfo=timezone.utc)
        p_session = claude_core.parse_reset_time(
            "You've hit your session limit · resets 3:50pm (UTC)",
            now_utc=now_dec,
            default_tz="America/Los_Angeles",
        )
        assert p_session is not None
        self.assertEqual(p_session.dt_utc, datetime(2026, 12, 1, 15, 50, 0, tzinfo=timezone.utc))

        p_5h = claude_core.parse_reset_time(
            "You've hit your 5-hour limit • resets 11am (America/Los_Angeles)",
            now_utc=datetime(2026, 11, 11, 9, 15, 0, tzinfo=timezone.utc),
            default_tz="America/Los_Angeles",
        )
        assert p_5h is not None
        self.assertEqual(p_5h.dt_utc, datetime(2026, 11, 11, 19, 0, 0, tzinfo=timezone.utc))

        out_5h = claude_core.classify_claude_result(1, "You've hit your 5-hour limit. Try again later.", "")
        self.assertEqual(out_5h.kind, "rate_limited")

        out_extra = claude_core.classify_claude_result(1, "You're out of extra usage · resets in 2 hours and 15 minutes", "")
        self.assertEqual(out_extra.kind, "rate_limited")

        out_login = claude_core.classify_claude_result(1, "Not logged in · Please run /login", "")
        self.assertEqual(out_login.kind, "auth_error")

        out_slash_only = claude_core.classify_claude_result(1, "Please run /login", "")
        self.assertEqual(out_slash_only.kind, "auth_error")

        ok_json = json.dumps({
            "type": "result",
            "is_error": False,
            "result": "Hi!",
            "total_cost_usd": 0.0002,
            "usage": {"input_tokens": 10, "output_tokens": 3},
        })
        out_ok = claude_core.classify_claude_result(0, ok_json, "")
        self.assertEqual(out_ok.kind, "succeeded")
        self.assertEqual(out_ok.message, "Hi!")
        self.assertAlmostEqual(out_ok.cost_usd or 0.0, 0.0002)
        self.assertEqual(out_ok.usage, {"input_tokens": 10, "output_tokens": 3})

    def test_config_from_env_backward_compatible_with_legacy_env(self):
        legacy_env = {
            "CLAUDE_MODEL": "haiku",
            "CLAUDE_PROMPT": "hi",
            "CLAUDE_EFFORT": "low",
            "CLAUDE_WORKDIR": "/tmp",
            "CLAUDE_PERMISSION_MODE": "dontAsk",
            "CLAUDE_DISABLE_TOOLS": "1",
            "CLAUDE_EPHEMERAL": "1",
            "CLAUDE_SAFE_MODE": "1",
            "CLAUDE_DISABLE_SLASH_COMMANDS": "1",
            "CLAUDE_LOG_FILE": "claude-warmup.log",
            "CLAUDE_MAX_RETRIES": "5",
            "CLAUDE_RETRY_DELAY_SECONDS": "60",
            "CLAUDE_ATTEMPT_TIMEOUT_SECONDS": "180",
            "CRON_BLOCK_NAME": "claude-warmup",
            "CRON_TIMEZONE": "America/Los_Angeles",
            "CRON_SCHEDULE": "0 7 * * *\n1 12 * * *",
        }
        cfg = claude_warmup.config_from_env(legacy_env)
        self.assertEqual(cfg.interval_seconds, 18060)
        self.assertEqual(cfg.post_reset_delay_seconds, 60)
        self.assertEqual(cfg.buffer_seconds, 3)
        self.assertEqual(cfg.block_name, "claude-warmup")
        self.assertEqual(cfg.tz_name, "America/Los_Angeles")


class ClaudeRollingScheduleStateTests(unittest.TestCase):
    def make_config(self, tmp: Path, **overrides) -> claude_warmup.ClaudeWarmupConfig:
        kwargs = dict(
            model="haiku",
            prompt="hi",
            effort="low",
            workdir=str(tmp),
            permission_mode="dontAsk",
            disable_tools=True,
            ephemeral=True,
            safe_mode=True,
            disable_slash_commands=True,
            log_file=tmp / "claude-warmup.log",
            interval_seconds=18060,
            post_reset_delay_seconds=60,
            buffer_seconds=3,
            max_retries=3,
            retry_delay_seconds=60,
            timeout_seconds=120,
            tz_name="America/Los_Angeles",
            block_name="claude-warmup",
            state_dir=tmp / "state",
            claude_bin="/usr/bin/env",
        )
        kwargs.update(overrides)
        return claude_warmup.ClaudeWarmupConfig(**kwargs)

    def test_limit_reached_shifts_5h_window_and_reanchors_after_success(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp)
            t_start = datetime(2026, 12, 13, 17, 2, 0, tzinfo=LA_TZ).timestamp()
            clock = FakeClock(t_start)

            claude_warmup.init_state(cfg, at_str="2026-12-13T17:02:00", time_fn=clock.time)

            calls = 0

            def fake_invoker(**kwargs):
                nonlocal calls
                calls += 1
                self.assertEqual(kwargs["tz_name"], "America/Los_Angeles")
                self.assertEqual(kwargs["model"], "haiku")
                clock.now += 10
                if calls == 1:
                    return claude_core.ClaudeOutcome(
                        kind="rate_limited",
                        message="You've hit your session limit · resets 8:53pm (America/Los_Angeles)",
                        api_error_status=429,
                    )
                return claude_core.ClaudeOutcome(
                    kind="succeeded",
                    message="Hey! How can I help you today?",
                    cost_usd=0.0001,
                    usage={"input_tokens": 120, "output_tokens": 8},
                )

            rc1 = claude_warmup.run_rolling(cfg, cron_mode=True, invoker=fake_invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc1, 0)
            self.assertEqual(calls, 1)

            st = claude_core.read_json(cfg.state_dir / "state.json")
            expected_lifted_target = datetime(2026, 12, 13, 20, 54, 3, tzinfo=LA_TZ).timestamp()
            self.assertEqual(st["next_run_epoch"], expected_lifted_target)
            self.assertEqual(st["schedule_reason"], "limit_lifted_adjustment")
            self.assertEqual(st["total_limit_adjustments"], 1)
            self.assertEqual(st["last_adjustment"]["window_kind"], "current-window")

            log_text = cfg.log_file.read_text(encoding="utf-8")
            self.assertIn("Usage limit reached (current-window)", log_text)
            self.assertIn("SCHEDULE ADJUSTMENT: adjusted 5h interval from 2026-12-13T17:02:00-08:00", log_text)
            self.assertIn("to limit-lifted time 2026-12-13T20:54:03-08:00", log_text)

            # Intermediate cron tick at 19:00:00 skips
            clock.now = datetime(2026, 12, 13, 19, 0, 0, tzinfo=LA_TZ).timestamp()
            rc_skip = claude_warmup.run_rolling(cfg, cron_mode=True, invoker=fake_invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc_skip, 0)
            self.assertEqual(calls, 1)

            # Cron tick at 20:54:00 sleeps 3s, succeeds at 20:54:13, rolls +5h1m to 01:55:13
            clock.now = expected_lifted_target - 3
            rc2 = claude_warmup.run_rolling(cfg, cron_mode=True, invoker=fake_invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc2, 0)
            self.assertEqual(calls, 2)
            self.assertEqual(clock.sleeps, [3.0])

            st2 = claude_core.read_json(cfg.state_dir / "state.json")
            expected_next_5h = datetime(2026, 12, 14, 1, 55, 13, tzinfo=LA_TZ).timestamp()
            self.assertEqual(st2["next_run_epoch"], expected_next_5h)
            self.assertEqual(st2["schedule_reason"], "rolling_5h")
            self.assertEqual(st2["total_successes"], 1)
            self.assertAlmostEqual(st2["cost_usd"], 0.0001)
            self.assertEqual(st2["usage"], {"input_tokens": 120, "output_tokens": 8})

    def test_boundary_skew_extended_limit_and_unparseable_rate_limit(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp)
            t0 = datetime(2026, 12, 13, 20, 54, 3, tzinfo=LA_TZ).timestamp()
            clock = FakeClock(t0)
            claude_warmup.init_state(cfg, at_str="2026-12-13T20:54:03", time_fn=clock.time)

            seq = [
                claude_core.ClaudeOutcome(kind="rate_limited", message="You've hit your session limit · resets 8:53pm (America/Los_Angeles)"),
                claude_core.ClaudeOutcome(kind="rate_limited", message="You've hit your usage limit. Try again later."),
                claude_core.ClaudeOutcome(kind="rate_limited", message="You've hit your weekly limit · resets Dec 16, 4:05am (America/Los_Angeles)"),
            ]
            idx = 0

            def invoker(**kwargs):
                nonlocal idx
                res = seq[idx]
                idx += 1
                clock.now += 1
                return res

            rc = claude_warmup.run_rolling(cfg, cron_mode=True, invoker=invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc, 0)
            self.assertEqual(idx, 2)
            self.assertEqual(clock.sleeps, [10.0])

            st_mid = claude_core.read_json(cfg.state_dir / "state.json")
            self.assertEqual(st_mid["schedule_reason"], "rate_limit_backoff")

            clock.now = st_mid["next_run_epoch"]
            rc2 = claude_warmup.run_rolling(cfg, cron_mode=True, invoker=invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc2, 0)
            self.assertEqual(idx, 3)

            st = claude_core.read_json(cfg.state_dir / "state.json")
            expected_dec16 = datetime(2026, 12, 16, 4, 6, 3, tzinfo=LA_TZ).timestamp()
            self.assertEqual(st["next_run_epoch"], expected_dec16)
            self.assertEqual(st["last_adjustment"]["window_kind"], "extended-window")

    def test_transient_auth_fatal_cooldown_log_rotation_and_flock(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp, max_retries=1, retry_delay_seconds=60)
            t0 = datetime(2026, 12, 13, 12, 0, 0, tzinfo=LA_TZ).timestamp()
            clock = FakeClock(t0)

            claude_warmup.init_state(cfg, at_str="2026-12-13T12:00:00", time_fn=clock.time)
            auth_fail = lambda **kw: claude_core.ClaudeOutcome(kind="auth_error", message="Not logged in · Please run /login", api_error_status=401)
            for attempt in range(1, claude_core.DEFAULT_MAX_AUTH_ERRORS + 1):
                clock.now = claude_core.read_json(cfg.state_dir / "state.json")["next_run_epoch"]
                rc = claude_warmup.run_rolling(cfg, cron_mode=True, inline_budget_seconds=0, invoker=auth_fail, sleep_fn=clock.sleep, time_fn=clock.time)
                self.assertEqual(rc, 0)
                st = claude_core.read_json(cfg.state_dir / "state.json")
                self.assertEqual(st["schedule_reason"], "auth_retry")
                self.assertEqual(st["auth_errors"], attempt)

            clock.now = claude_core.read_json(cfg.state_dir / "state.json")["next_run_epoch"]
            rc_cd = claude_warmup.run_rolling(cfg, cron_mode=True, inline_budget_seconds=0, invoker=auth_fail, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc_cd, 1)
            st_cd = claude_core.read_json(cfg.state_dir / "state.json")
            self.assertEqual(st_cd["schedule_reason"], "rolling_5h_after_auth_cooldown")
            self.assertIn("claude auth login", cfg.log_file.read_text(encoding="utf-8"))

            # Log rotation when due
            cfg.log_file.write_bytes(b"x" * (claude_warmup.DEFAULT_LOG_ROTATE_BYTES + 10))
            claude_warmup.init_state(cfg, at_str="2026-12-13T12:00:00", time_fn=lambda: t0)
            rc_rot = claude_warmup.run_rolling(
                cfg,
                cron_mode=True,
                invoker=lambda **kw: claude_core.ClaudeOutcome(kind="succeeded", message="ok"),
                time_fn=lambda: t0,
            )
            self.assertEqual(rc_rot, 0)
            self.assertTrue(cfg.log_file.with_name("claude-warmup.log.1").exists())

            # Concurrency flock check
            cfg2 = self.make_config(tmp / "c2")
            now_epoch = time.time()
            claude_warmup.init_state(cfg2, force_now=True, time_fn=lambda: now_epoch)
            entered = threading.Event()
            release = threading.Event()

            def slow_invoker(**kw):
                entered.set()
                release.wait(timeout=2.0)
                return claude_core.ClaudeOutcome(kind="succeeded", message="ok")

            res_holder: list[int] = []
            t_main = threading.Thread(target=lambda: res_holder.append(claude_warmup.run_rolling(cfg2, cron_mode=True, invoker=slow_invoker)))
            t_main.start()
            self.assertTrue(entered.wait(timeout=2.0))
            rc_concurrent_cron = claude_warmup.run_rolling(cfg2, cron_mode=True)
            rc_concurrent_manual = claude_warmup.run_rolling(cfg2, cron_mode=False)
            release.set()
            t_main.join()
            self.assertEqual(res_holder, [0])
            self.assertEqual(rc_concurrent_cron, 0)
            self.assertEqual(rc_concurrent_manual, 1)

    def test_boundary_backoff_corrupt_state_stale_reset_and_error_paths(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp, max_retries=1, retry_delay_seconds=100)
            t0 = datetime(2026, 12, 13, 18, 37, 0, tzinfo=LA_TZ).timestamp()
            clock = FakeClock(t0)

            # Corrupt state.json recovers cleanly and transient cooldown keeps rolling schedule
            cfg.state_dir.mkdir(parents=True)
            (cfg.state_dir / "state.json").write_text("{corrupt", encoding="utf-8")

            fail_transient = lambda **kw: claude_core.ClaudeOutcome(kind="transient_error", message="503 Service Unavailable")
            rc1 = claude_warmup.run_rolling(cfg, cron_mode=True, invoker=fail_transient, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc1, 0)
            st1 = claude_core.read_json(cfg.state_dir / "state.json")
            self.assertEqual(st1["schedule_reason"], "transient_retry")
            self.assertEqual(st1["next_run_epoch"], t0 + 100)

            clock.now = st1["next_run_epoch"]
            rc2 = claude_warmup.run_rolling(cfg, cron_mode=True, invoker=fail_transient, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc2, 0)
            st2 = claude_core.read_json(cfg.state_dir / "state.json")
            self.assertEqual(st2["schedule_reason"], "rolling_5h_after_transient_cooldown")
            self.assertEqual(st2["next_run_epoch"], clock.now + cfg.interval_seconds)
            self.assertIn("WARN: state file", cfg.log_file.read_text(encoding="utf-8"))

            # Progressive boundary backoff ladder [10, 20, 30, 60, 120, 300, 600]
            state = claude_warmup.default_state(t0, cfg.tz_name, "rolling_5h")
            observed_delays: list[int] = []
            for i in range(7):
                now_step = t0 + 5 + i
                claude_warmup.apply_outcome_to_state(
                    outcome=claude_core.ClaudeOutcome(kind="rate_limited", message="You've hit your session limit · resets 6:37pm"),
                    state=state,
                    now_after=now_step,
                    config=cfg,
                    cron_mode=True,
                )
                observed_delays.append(int(round(state["next_run_epoch"] - now_step)))
            self.assertEqual(observed_delays, [10, 20, 30, 60, 120, 300, 600])

            # set_next_run resets stale retry counters
            state["transient_errors"] = 4
            state["auth_errors"] = 2
            state["boundary_retries"] = 5
            claude_core.atomic_write_json(cfg.state_dir / "state.json", state)
            st_reset = claude_warmup.set_next_run(cfg, "2099-01-01T07:00:00", time_fn=lambda: t0)
            self.assertEqual(st_reset["transient_errors"], 0)
            self.assertEqual(st_reset["auth_errors"], 0)
            self.assertEqual(st_reset["boundary_retries"], 0)

            # CLAUDE_INITIAL_TIME initializes fresh state at configured clock time
            cfg_init = self.make_config(tmp / "init_cfg", initial_time="20:00")
            st_init, action = claude_warmup.init_state(cfg_init, time_fn=lambda: t0)
            self.assertEqual(action, "initialized_at_config")
            self.assertEqual(st_init["schedule_reason"], "initial_time_config")
            self.assertIn("2026-12-13T20:00:00-08:00", st_init["next_run_iso"])

            # Missing claude binary and missing workdir handled cleanly inside run_rolling
            cfg_missing = self.make_config(tmp / "missing", claude_bin=str(tmp / "nope"))
            self.assertEqual(claude_warmup.run_rolling(cfg_missing, cron_mode=True, time_fn=lambda: t0), 1)
            self.assertIn("Configured claude binary not found", cfg_missing.log_file.read_text(encoding="utf-8"))

            cfg_baddir = self.make_config(tmp / "baddir", workdir=str(tmp / "no_such_dir"))
            self.assertEqual(claude_warmup.run_rolling(cfg_baddir, cron_mode=True, time_fn=lambda: t0), 1)
            self.assertIn("CLAUDE_WORKDIR does not exist", cfg_baddir.log_file.read_text(encoding="utf-8"))

            # Fatal error returns 1 and cools down
            self.assertEqual(
                claude_warmup.run_rolling(
                    cfg,
                    cron_mode=False,
                    invoker=lambda **kw: claude_core.ClaudeOutcome(kind="fatal_error", message="error: unknown option '--bad'"),
                    sleep_fn=clock.sleep,
                    time_fn=clock.time,
                ),
                1,
            )
            self.assertEqual(claude_core.read_json(cfg.state_dir / "state.json")["schedule_reason"], "fatal_cooldown")

            # Real subprocess timeout kills hung claude process cleanly
            hang_claude = tmp / "hang_claude"
            hang_claude.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n", encoding="utf-8")
            hang_claude.chmod(hang_claude.stat().st_mode | stat.S_IXUSR)
            t_start = time.monotonic()
            out_hang = claude_core.invoke_claude(
                claude_bin=str(hang_claude),
                model="haiku",
                prompt="hi",
                effort="low",
                workdir=str(tmp),
                tz_name="America/Los_Angeles",
                timeout_seconds=1,
            )
            self.assertEqual(out_hang.kind, "transient_error")
            self.assertIn("timed out", out_hang.message)
            self.assertLess(time.monotonic() - t_start, 3.0)


class ClaudeShellIntegrationTests(unittest.TestCase):
    def test_install_claude_cron_and_claude_warmup_sh_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_bin = tmp / "bin"
            fake_bin.mkdir()

            existing_cron = (
                "# BEGIN codex-warmup\n"
                "* * * * * /home/zihaod/Dev/agent-warmup/scripts/warmup.sh --cron\n"
                "# END codex-warmup\n"
                "# BEGIN claude-warmup\n"
                "0 15 * * * /old/claude-warmup.sh\n"
                "1 20 * * * /old/claude-warmup.sh\n"
                "# END claude-warmup\n"
            )
            fake_crontab, store = make_fake_crontab(tmp, existing_cron)

            counter_file = tmp / "calls.txt"
            args_log = tmp / "args.json"
            fake_claude = fake_bin / "claude"
            fake_claude.write_text(
                f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

assert os.environ.get("TZ") == "America/Los_Angeles"
assert sys.stdin.read() == ""
Path({str(args_log)!r}).write_text(json.dumps(sys.argv[1:]))
p = Path({str(counter_file)!r})
n = int(p.read_text()) + 1 if p.exists() else 1
p.write_text(str(n))
if n == 1:
    print(json.dumps({{
        "type": "result",
        "is_error": True,
        "api_error_status": 429,
        "result": "You've hit your session limit · resets Nov 15th, 2099 6:36 PM (America/Los_Angeles)",
        "total_cost_usd": 0,
    }}))
    sys.exit(1)
print(json.dumps({{
    "type": "result",
    "is_error": False,
    "result": "Hi!",
    "total_cost_usd": 0.0001,
    "usage": {{"input_tokens": 50, "output_tokens": 2}},
}}))
""",
                encoding="utf-8",
            )
            fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)

            state_dir = tmp / "state"
            log_file = tmp / "claude-warmup.log"
            env_file = tmp / ".env.claude"
            env_file.write_text(
                f"""CLAUDE_MODEL="haiku"
CLAUDE_PROMPT="hi"
CLAUDE_EFFORT="low"
CLAUDE_WORKDIR="{tmp}"
CLAUDE_PERMISSION_MODE="dontAsk"
CLAUDE_DISABLE_TOOLS="1"
CLAUDE_EPHEMERAL="1"
CLAUDE_SAFE_MODE="1"
CLAUDE_DISABLE_SLASH_COMMANDS="1"
CLAUDE_LOG_FILE="{log_file}"
CLAUDE_STATE_DIR="{state_dir}"
CLAUDE_INTERVAL_SECONDS="18060"
CLAUDE_POST_RESET_DELAY_SECONDS="60"
CLAUDE_BUFFER_SECONDS="3"
CLAUDE_MAX_RETRIES="5"
CLAUDE_RETRY_DELAY_SECONDS="60"
CLAUDE_ATTEMPT_TIMEOUT_SECONDS="30"
CRON_BLOCK_NAME="claude-warmup"
CRON_TIMEZONE="America/Los_Angeles"
CRON_SCHEDULE="0 7 * * *
1 12 * * *"
""",
                encoding="utf-8",
            )

            sub_env = os.environ.copy()
            sub_env["PATH"] = f"{fake_bin}:{sub_env.get('PATH', '')}"
            sub_env["CLAUDE_WARMUP_ENV"] = str(env_file)
            sub_env["CRONTAB_BIN"] = str(fake_crontab)

            # 1. Install rolling cron: replaces fixed slots with rolling ticker, keeps codex-warmup
            res_install = subprocess.run(
                ["bash", str(INSTALL_SH)],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("NOTE: CRON_SCHEDULE is ignored", res_install.stderr)
            cron_text = store.read_text(encoding="utf-8")
            self.assertIn("# BEGIN codex-warmup", cron_text)
            self.assertNotIn("/old/claude-warmup.sh", cron_text)
            self.assertIn("* * * * * PATH=", cron_text)
            self.assertIn("claude-warmup.sh --cron", cron_text)

            # 2. --cron tick hits future limit -> adjusts schedule to 2099-11-15T18:37:03-08:00
            res_tick1 = subprocess.run(
                ["bash", str(WARMUP_SH), "--cron"],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(res_tick1.stdout, "")
            self.assertEqual(counter_file.read_text(encoding="utf-8"), "1")
            argv_used = json.loads(args_log.read_text(encoding="utf-8"))
            self.assertEqual(
                argv_used,
                [
                    "-p",
                    "--model", "haiku",
                    "--effort", "low",
                    "--permission-mode", "dontAsk",
                    "--tools", "",
                    "--no-session-persistence",
                    "--safe-mode",
                    "--disable-slash-commands",
                    "--output-format", "json",
                    "hi",
                ],
            )
            st1 = codex_core.read_json(state_dir / "state.json")
            self.assertEqual(st1["schedule_reason"], "limit_lifted_adjustment")
            self.assertIn("2099-11-15T18:37:03-08:00", st1["next_run_iso"])
            self.assertIn("SCHEDULE ADJUSTMENT:", log_file.read_text(encoding="utf-8"))

            # 3. Re-running install-claude-cron.sh preserves adjusted 2099 time
            subprocess.run(["bash", str(INSTALL_SH)], env=sub_env, capture_output=True, text=True, check=True)
            st_preserved = codex_core.read_json(state_dir / "state.json")
            self.assertEqual(st_preserved["next_run_epoch"], st1["next_run_epoch"])

            # 4. --status reports cron_installed=True and adjusted state
            res_status = subprocess.run(
                ["bash", str(WARMUP_SH), "--status"],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            status_data = json.loads(res_status.stdout)
            self.assertTrue(status_data["cron_installed"])
            self.assertEqual(status_data["state"]["schedule_reason"], "limit_lifted_adjustment")

            # 5. Manual claude-warmup.sh succeeds and resets rolling interval to ~now + 18060s
            t_before = time.time()
            res_manual = subprocess.run(
                ["bash", str(WARMUP_SH)],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(counter_file.read_text(encoding="utf-8"), "2")
            self.assertIn("Next 5h rolling warmup scheduled for", res_manual.stdout)
            st_ok = codex_core.read_json(state_dir / "state.json")
            self.assertEqual(st_ok["schedule_reason"], "rolling_5h")
            self.assertGreaterEqual(st_ok["next_run_epoch"], t_before + 18060 - 5)

            # 6. --set-next and install-claude-cron.sh --at / --now work cleanly
            subprocess.run(
                ["bash", str(WARMUP_SH), "--set-next", "2099-01-01T07:00:00"],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            st_manual = codex_core.read_json(state_dir / "state.json")
            self.assertEqual(st_manual["schedule_reason"], "manual_set_next")
            self.assertIn("2099-01-01T07:00:00-08:00", st_manual["next_run_iso"])

            subprocess.run(
                ["bash", str(INSTALL_SH), "--at", "2099-02-02T08:00:00"],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            st_at = codex_core.read_json(state_dir / "state.json")
            self.assertEqual(st_at["schedule_reason"], "manual_init_at")
            self.assertIn("2099-02-02T08:00:00-08:00", st_at["next_run_iso"])

            t_now_check = time.time()
            subprocess.run(
                ["bash", str(INSTALL_SH), "--now"],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            st_now = codex_core.read_json(state_dir / "state.json")
            self.assertEqual(st_now["schedule_reason"], "manual_init_now")
            self.assertLessEqual(abs(st_now["next_run_epoch"] - t_now_check), 5.0)

            # 7. --remove removes only claude-warmup block
            subprocess.run(
                ["bash", str(INSTALL_SH), "--remove"],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            final_cron = store.read_text(encoding="utf-8")
            self.assertIn("# BEGIN codex-warmup", final_cron)
            self.assertNotIn("claude-warmup", final_cron)

            # 8. --at + --now mutually exclusive; --remove works without .env.claude
            bad_flags = subprocess.run(
                ["bash", str(INSTALL_SH), "--at", "03:04", "--now"],
                env=sub_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(bad_flags.returncode, 2)

            no_env = sub_env.copy()
            no_env["CLAUDE_WARMUP_ENV"] = str(tmp / "missing.env")
            rm_no_env = subprocess.run(
                ["bash", str(INSTALL_SH), "--remove"],
                env=no_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("existed=False", rm_no_env.stdout)

    def test_relative_env_xdg_state_home_explicit_bin_and_disabled_flags(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            custom_claude_dir = tmp / "custom-claude"
            custom_claude_dir.mkdir()
            args_log = tmp / "args.json"
            custom_claude = custom_claude_dir / "claude"
            custom_claude.write_text(
                f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
Path({str(args_log)!r}).write_text(json.dumps(sys.argv[1:]))
print(json.dumps({{"type": "result", "is_error": False, "result": "ok"}}))
""",
                encoding="utf-8",
            )
            custom_claude.chmod(custom_claude.stat().st_mode | stat.S_IXUSR)

            fake_crontab, store = make_fake_crontab(tmp, "")
            xdg_dir = tmp / "xdg-state"
            rel_env_path = Path("sub") / ".env.claude.rel"
            (tmp / "sub").mkdir()
            (tmp / rel_env_path).write_text(
                f"""CLAUDE_MODEL="haiku"
CLAUDE_PROMPT="hi"
CLAUDE_EFFORT="low"
CLAUDE_WORKDIR="{tmp}"
CLAUDE_PERMISSION_MODE="dontAsk"
CLAUDE_DISABLE_TOOLS="0"
CLAUDE_EPHEMERAL="0"
CLAUDE_SAFE_MODE="0"
CLAUDE_DISABLE_SLASH_COMMANDS="0"
CLAUDE_LOG_FILE="{tmp / 'claude-warmup.log'}"
CLAUDE_BIN="{custom_claude}"
CLAUDE_MAX_RETRIES="5"
CLAUDE_RETRY_DELAY_SECONDS="60"
CLAUDE_ATTEMPT_TIMEOUT_SECONDS="30"
CRON_BLOCK_NAME="claude-warmup-rel"
CRON_TIMEZONE="America/Los_Angeles"
""",
                encoding="utf-8",
            )

            sub_env = os.environ.copy()
            sub_env["CLAUDE_WARMUP_ENV"] = str(rel_env_path)
            sub_env["XDG_STATE_HOME"] = str(xdg_dir)
            sub_env["CRONTAB_BIN"] = str(fake_crontab)
            sub_env.pop("CLAUDE_STATE_DIR", None)

            subprocess.run(
                ["bash", str(INSTALL_SH), "--at", "2099-03-01T07:00:00"],
                cwd=str(tmp),
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            cron_line = store.read_text(encoding="utf-8")
            resolved_env = str((tmp / rel_env_path).resolve())
            resolved_state = str((xdg_dir / "agent-warmup" / "claude-warmup-rel").resolve())
            self.assertIn(f"CLAUDE_WARMUP_ENV={resolved_env}", cron_line)
            self.assertIn(f"CLAUDE_STATE_DIR={resolved_state}", cron_line)
            self.assertIn(str(custom_claude_dir), cron_line)

            subprocess.run(
                ["bash", str(WARMUP_SH)],
                cwd=str(tmp),
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            argv_used = json.loads(args_log.read_text(encoding="utf-8"))
            self.assertEqual(
                argv_used,
                [
                    "-p",
                    "--model", "haiku",
                    "--effort", "low",
                    "--permission-mode", "dontAsk",
                    "--output-format", "json",
                    "hi",
                ],
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
