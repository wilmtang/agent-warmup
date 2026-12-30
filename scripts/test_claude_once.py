#!/usr/bin/env python3
"""Unit and integration tests for scripts/claude-once.py."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from zoneinfo import ZoneInfo


SCRIPT_PATH = Path(__file__).resolve().parent / "claude-once.py"
SPEC = importlib.util.spec_from_file_location("claude_once", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
claude_once = importlib.util.module_from_spec(SPEC)
sys.modules["claude_once"] = claude_once
SPEC.loader.exec_module(claude_once)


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


class ParseResetTimeTests(unittest.TestCase):
    def test_real_cli_utc_and_la_messages(self):
        now = datetime(2026, 11, 11, 9, 15, 0, tzinfo=timezone.utc)  # 01:15 PST
        p_utc = claude_once.parse_reset_time("You've hit your weekly limit · resets 7pm (UTC)", now_utc=now)
        self.assertIsNotNone(p_utc)
        assert p_utc is not None
        self.assertEqual(p_utc.dt_utc, datetime(2026, 11, 11, 19, 0, 0, tzinfo=timezone.utc))

        p_la = claude_once.parse_reset_time(
            "You've hit your weekly limit · resets 11am (America/Los_Angeles)",
            now_utc=now,
        )
        self.assertIsNotNone(p_la)
        assert p_la is not None
        self.assertEqual(p_la.dt_utc, datetime(2026, 11, 11, 19, 0, 0, tzinfo=timezone.utc))

    def test_minutes_and_12am_12pm_and_24h(self):
        now = datetime(2026, 11, 11, 9, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            claude_once.parse_reset_time("resets 11:05am (America/Los_Angeles)", now_utc=now).dt_utc,
            datetime(2026, 11, 11, 11, 5, 0, tzinfo=LA_TZ).astimezone(timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("resets 12pm (UTC)", now_utc=now).dt_utc,
            datetime(2026, 11, 11, 12, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("resets 12am (UTC)", now_utc=now).dt_utc,
            datetime(2026, 11, 12, 0, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("resets 19:30 (UTC)", now_utc=now).dt_utc,
            datetime(2026, 11, 11, 19, 30, 0, tzinfo=timezone.utc),
        )

    def test_boundary_skew_does_not_roll_to_tomorrow(self):
        # At 11:00:05 AM PST, if Claude still says "resets 11am", keep today 11:00:00 (delta = -5s)
        now_5s = datetime(2026, 11, 11, 11, 0, 5, tzinfo=LA_TZ).astimezone(timezone.utc)
        parsed = claude_once.parse_reset_time("You've hit your weekly limit · resets 11am (America/Los_Angeles)", now_utc=now_5s)
        self.assertEqual(parsed.dt_utc, datetime(2026, 11, 11, 19, 0, 0, tzinfo=timezone.utc))

        # At 11:45:00 AM PST, still within 60-min boundary window
        now_45m = datetime(2026, 11, 11, 11, 45, 0, tzinfo=LA_TZ).astimezone(timezone.utc)
        parsed_45 = claude_once.parse_reset_time("resets 11am (America/Los_Angeles)", now_utc=now_45m)
        self.assertEqual(parsed_45.dt_utc, datetime(2026, 11, 11, 19, 0, 0, tzinfo=timezone.utc))

        # At 13:00:00 PM PST (> 1 hour past 11am), 11am means tomorrow
        now_2h = datetime(2026, 11, 11, 13, 0, 0, tzinfo=LA_TZ).astimezone(timezone.utc)
        parsed_tomorrow = claude_once.parse_reset_time("resets 11am (America/Los_Angeles)", now_utc=now_2h)
        self.assertEqual(parsed_tomorrow.dt_utc, datetime(2026, 11, 12, 19, 0, 0, tzinfo=timezone.utc))

    def test_explicit_dates_weekdays_year_wrap_and_sat_strip_bug(self):
        now = datetime(2026, 11, 11, 9, 0, 0, tzinfo=timezone.utc)  # Wed Nov 11
        self.assertEqual(
            claude_once.parse_reset_time("resets Nov 12, 11am (America/Los_Angeles)", now_utc=now).dt_utc,
            datetime(2026, 11, 12, 19, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("resets Nov 11th at 7:30pm (UTC)", now_utc=now).dt_utc,
            datetime(2026, 11, 11, 19, 30, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("You've hit your weekly limit · resets Nov 11 at 11:00am (America/Los_Angeles)", now_utc=now).dt_utc,
            datetime(2026, 11, 11, 19, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("resets 12 Nov 7pm (UTC)", now_utc=now).dt_utc,
            datetime(2026, 11, 12, 19, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("resets 2026-11-15 19:00 (UTC)", now_utc=now).dt_utc,
            datetime(2026, 11, 15, 19, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("resets 11/14 11:00 AM (America/Los_Angeles)", now_utc=now).dt_utc,
            datetime(2026, 11, 14, 19, 0, 0, tzinfo=timezone.utc),
        )
        # Ensure "Sat" is NOT corrupted to "S" by character stripping!
        self.assertEqual(
            claude_once.parse_reset_time("resets Sat 11am (America/Los_Angeles)", now_utc=now).dt_utc,
            datetime(2026, 11, 14, 19, 0, 0, tzinfo=timezone.utc),
        )
        # Explicit today's date 2 hours ago must NOT roll forward 1 year to 2027
        now_after = datetime(2026, 11, 11, 21, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            claude_once.parse_reset_time("resets Nov 11, 7pm (UTC)", now_utc=now_after).dt_utc,
            datetime(2026, 11, 11, 19, 0, 0, tzinfo=timezone.utc),
        )
        # Year boundary Dec 31 -> Jan 2
        dec31 = datetime(2026, 12, 31, 20, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            claude_once.parse_reset_time("resets Jan 2, 11am (America/Los_Angeles)", now_utc=dec31).dt_utc,
            datetime(2027, 1, 2, 19, 0, 0, tzinfo=timezone.utc),
        )

    def test_relative_pipe_and_offsets(self):
        now = datetime(2026, 11, 11, 9, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            claude_once.parse_reset_time("resets in 5 minutes", now_utc=now).dt_utc,
            datetime(2026, 11, 11, 9, 5, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("Claude AI usage limit reached|1794423600", now_utc=now).dt_utc,
            datetime.fromtimestamp(1794423600, tz=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("resets 11am (UTC-08:00)", now_utc=now).dt_utc,
            datetime(2026, 11, 11, 19, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            claude_once.parse_reset_time("resets 7pm UTC · see settings", now_utc=now).dt_utc,
            datetime(2026, 11, 11, 19, 0, 0, tzinfo=timezone.utc),
        )


class ClassifyResultTests(unittest.TestCase):
    def test_classify_real_json_rate_limit(self):
        raw = json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "api_error_status": 429,
            "result": "You've hit your weekly limit · resets 11am (America/Los_Angeles)",
            "total_cost_usd": 0,
        })
        out = claude_once.classify_claude_result(1, raw, "")
        self.assertEqual(out.kind, "rate_limited")
        self.assertEqual(out.api_error_status, 429)

        # Even if returncode were 0 with is_error=True + rate limit text
        out0 = claude_once.classify_claude_result(0, raw, "")
        self.assertEqual(out0.kind, "rate_limited")

    def test_classify_success_transient_auth_fatal(self):
        ok_raw = json.dumps({"type": "result", "is_error": False, "result": "Hello!", "total_cost_usd": 0.0001})
        out_ok = claude_once.classify_claude_result(0, ok_raw, "")
        self.assertEqual(out_ok.kind, "succeeded")
        self.assertEqual(out_ok.message, "Hello!")
        self.assertAlmostEqual(out_ok.cost_usd or 0.0, 0.0001)

        self.assertEqual(claude_once.classify_claude_result(124, "", "").kind, "transient_error")
        self.assertEqual(claude_once.classify_claude_result(1, "", "529 Overloaded").kind, "transient_error")
        self.assertEqual(claude_once.classify_claude_result(1, "Please run claude login", "").kind, "auth_error")
        self.assertEqual(claude_once.classify_claude_result(2, "", "error: unknown option '--bad'").kind, "fatal_error")


class CronAndRunnerSimulationTests(unittest.TestCase):
    def test_crontab_preserves_existing_blocks(self):
        existing = (
            "# BEGIN claude-warmup\n"
            "0 15 * * * /home/zihaod/Dev/agent-warmup/scripts/claude-warmup.sh\n"
            "# END claude-warmup\n"
            "# BEGIN codex-warmup\n"
            "0 15 * * * /home/zihaod/Dev/agent-warmup/scripts/warmup.sh\n"
            "# END codex-warmup\n"
        )
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            crontab_bin, store = make_fake_crontab(tmp, existing)
            claude_once.install_cron_block(
                script_path=SCRIPT_PATH,
                state_dir=tmp / "state",
                claude_bin="/home/zihaod/.local/bin/claude",
                crontab_bin=str(crontab_bin),
            )
            after_install = store.read_text(encoding="utf-8")
            self.assertIn("# BEGIN claude-warmup\n0 15 * * *", after_install)
            self.assertIn("# BEGIN codex-warmup\n0 15 * * *", after_install)
            self.assertIn("# BEGIN claude-warmup-once\n* * * * *", after_install)

            # Re-install is idempotent (only one claude-warmup-once block)
            claude_once.install_cron_block(
                script_path=SCRIPT_PATH,
                state_dir=tmp / "state",
                claude_bin="/home/zihaod/.local/bin/claude",
                crontab_bin=str(crontab_bin),
            )
            self.assertEqual(store.read_text(encoding="utf-8").count("# BEGIN claude-warmup-once"), 1)

            removed = claude_once.remove_cron_block(crontab_bin=str(crontab_bin))
            self.assertTrue(removed)
            self.assertEqual(store.read_text(encoding="utf-8"), existing)

    def test_end_to_end_boundary_retry_reschedule_and_success(self):
        target_dt = datetime(2026, 11, 11, 11, 0, 0, tzinfo=LA_TZ)
        target_epoch = target_dt.timestamp()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            state_dir.mkdir()
            crontab_bin, store = make_fake_crontab(tmp, "# keep me\n0 15 * * * existing-job\n")
            claude_once.install_cron_block(
                script_path=SCRIPT_PATH,
                state_dir=state_dir,
                claude_bin="/usr/bin/env",
                crontab_bin=str(crontab_bin),
            )
            claude_once.atomic_write_json(
                state_dir / "state.json",
                {
                    "status": "pending",
                    "timezone": "America/Los_Angeles",
                    "next_run_epoch": target_epoch + 3,
                    "buffer_seconds": 3,
                    "model": "haiku",
                    "prompt": "hello",
                    "effort": "low",
                    "workdir": "/tmp",
                    "claude_bin": "/usr/bin/env",
                    "attempts": 0,
                    "rate_limit_attempts": 0,
                    "boundary_retries": 0,
                },
            )

            calls = 0

            def fake_invoker(**kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    # Boundary lag at 11:00:03 -> still says resets 11am
                    return claude_once.ClaudeOutcome(
                        kind="rate_limited",
                        message="You've hit your weekly limit · resets 11am (America/Los_Angeles)",
                        api_error_status=429,
                    )
                if calls == 2:
                    # At 11:00:13 -> says resets 11:05am (287s away -> must exit and reschedule via cron)
                    return claude_once.ClaudeOutcome(
                        kind="rate_limited",
                        message="You've hit your weekly limit · resets 11:05am (America/Los_Angeles)",
                        api_error_status=429,
                    )
                return claude_once.ClaudeOutcome(
                    kind="succeeded",
                    message="Hello!",
                    cost_usd=0.0001,
                )

            # Tick 1: way before 11:00 -> does nothing
            clock = FakeClock(target_epoch - 600)
            rc = claude_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=fake_invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 0)

            # Tick 2: 11:00:01 -> sleeps 2s -> attempt 1 (boundary 10s sleep) -> attempt 2 (reschedules to 11:05:03)
            clock.now = target_epoch + 1
            rc = claude_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=fake_invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 2)
            self.assertEqual(clock.sleeps, [2.0, 10.0])
            st = claude_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "pending")
            expected_1105 = datetime(2026, 11, 11, 11, 5, 3, tzinfo=LA_TZ).timestamp()
            self.assertEqual(st["next_run_epoch"], expected_1105)

            # Tick 3: 11:03:01 -> still waiting
            clock.now = target_epoch + 181
            rc = claude_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=fake_invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 2)

            # Tick 4: 11:05:01 -> sleeps 2s -> succeeds -> cleans cron
            clock.now = expected_1105 - 2
            rc = claude_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=fake_invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 3)
            st = claude_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "succeeded")
            self.assertNotIn("claude-warmup-once", store.read_text(encoding="utf-8"))
            self.assertIn("0 15 * * * existing-job", store.read_text(encoding="utf-8"))

            # Tick 5: subsequent run never calls claude again
            rc = claude_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=fake_invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 3)

    def test_real_subprocess_fake_claude_and_timeout_and_flock(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            state_dir.mkdir()
            fake_claude = tmp / "claude"
            counter_file = tmp / "calls.txt"
            fake_claude.write_text(
                f"""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

assert os.environ.get("TZ") == "America/Los_Angeles"
assert sys.stdin.read() == ""
p = Path({str(counter_file)!r})
n = int(p.read_text()) + 1 if p.exists() else 1
p.write_text(str(n))
if sys.argv[-1] == "hang":
    time.sleep(5)
if n == 1:
    print(json.dumps({{
        "type": "result",
        "is_error": True,
        "api_error_status": 429,
        "result": "You've hit your weekly limit · resets in 1 second",
        "total_cost_usd": 0,
    }}))
    sys.exit(1)
print(json.dumps({{
    "type": "result",
    "is_error": False,
    "result": "Hello!",
    "total_cost_usd": 0.0001,
}}))
""",
                encoding="utf-8",
            )
            fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)

            crontab_bin, _ = make_fake_crontab(tmp, "")
            now_epoch = time.time()
            claude_once.atomic_write_json(
                state_dir / "state.json",
                {
                    "status": "pending",
                    "timezone": "America/Los_Angeles",
                    "next_run_epoch": now_epoch - 1,
                    "buffer_seconds": 0,
                    "model": "haiku",
                    "prompt": "hello",
                    "effort": "low",
                    "workdir": str(tmp),
                    "claude_bin": str(fake_claude),
                    "timeout_seconds": 10,
                    "attempts": 0,
                },
            )
            rc = claude_once.run_once(state_dir, crontab_bin=str(crontab_bin))
            self.assertEqual(rc, 0)
            st = claude_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "succeeded")
            self.assertEqual(st["attempts"], 2)

            # Timeout kills hung process promptly
            t0 = time.monotonic()
            out_hang = claude_once.invoke_claude(
                claude_bin=str(fake_claude),
                model="haiku",
                prompt="hang",
                effort="low",
                workdir=str(tmp),
                tz_name="America/Los_Angeles",
                timeout_seconds=1,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(out_hang.kind, "transient_error")
            self.assertLess(elapsed, 3.0)

            # Concurrency flock check
            slow_claude = tmp / "slow_claude"
            slow_claude.write_text(
                """#!/usr/bin/env python3
import json, time
time.sleep(0.5)
print(json.dumps({"type": "result", "is_error": False, "result": "ok"}))
""",
                encoding="utf-8",
            )
            slow_claude.chmod(slow_claude.stat().st_mode | stat.S_IXUSR)
            state_dir2 = tmp / "state2"
            state_dir2.mkdir()
            claude_once.atomic_write_json(
                state_dir2 / "state.json",
                {
                    "status": "pending",
                    "timezone": "America/Los_Angeles",
                    "next_run_epoch": time.time() - 1,
                    "buffer_seconds": 0,
                    "model": "haiku",
                    "prompt": "hello",
                    "effort": "low",
                    "workdir": str(tmp),
                    "claude_bin": str(slow_claude),
                    "attempts": 0,
                },
            )
            results: list[int] = []
            t1 = threading.Thread(target=lambda: results.append(claude_once.run_once(state_dir2, crontab_bin=str(crontab_bin))))
            t2 = threading.Thread(target=lambda: results.append(claude_once.run_once(state_dir2, crontab_bin=str(crontab_bin))))
            t1.start()
            time.sleep(0.05)
            t2.start()
            t1.join()
            t2.join()
            self.assertEqual(results, [0, 0])
            self.assertEqual(claude_once.read_json(state_dir2 / "state.json")["attempts"], 1)

    def test_transient_recovery_and_auth_abort_and_crontab_error_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            state_dir.mkdir()
            crontab_bin, store = make_fake_crontab(tmp, "0 15 * * * keep\n")
            claude_once.install_cron_block(
                script_path=SCRIPT_PATH,
                state_dir=state_dir,
                claude_bin="/usr/bin/env",
                crontab_bin=str(crontab_bin),
            )
            clock = FakeClock(1794423600.0)
            claude_once.atomic_write_json(
                state_dir / "state.json",
                {
                    "status": "pending",
                    "timezone": "America/Los_Angeles",
                    "next_run_epoch": clock.now,
                    "buffer_seconds": 3,
                    "model": "haiku",
                    "prompt": "hello",
                    "effort": "low",
                    "workdir": "/tmp",
                    "claude_bin": "/usr/bin/env",
                    "attempts": 0,
                    "max_auth_errors": 2,
                },
            )

            seq = [
                claude_once.ClaudeOutcome(kind="transient_error", message="529 Overloaded", api_error_status=529),
                claude_once.ClaudeOutcome(kind="auth_error", message="Not logged in", api_error_status=401),
                claude_once.ClaudeOutcome(kind="auth_error", message="Not logged in", api_error_status=401),
                claude_once.ClaudeOutcome(kind="auth_error", message="Not logged in", api_error_status=401),
            ]
            idx = 0

            def invoker(**kwargs):
                nonlocal idx
                res = seq[idx]
                idx += 1
                return res

            # Attempt 1: transient 15s (inline), Attempt 2: auth 30s (inline), Attempt 3: auth 60s (>75s budget -> exits 0)
            rc1 = claude_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc1, 0)
            st = claude_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "pending")
            self.assertEqual(st["transient_errors"], 1)
            self.assertEqual(st["auth_errors"], 2)

            # Next tick at rescheduled time hits 3rd auth error -> aborts and cleans cron
            clock.now = st["next_run_epoch"]
            rc2 = claude_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc2, 1)
            st = claude_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "failed")
            self.assertNotIn("claude-warmup-once", store.read_text(encoding="utf-8"))
            self.assertIn("0 15 * * * keep", store.read_text(encoding="utf-8"))

            # Non-"no crontab for" error must raise RuntimeError rather than returning empty
            bad_crontab = tmp / "bad_crontab"
            bad_crontab.write_text("#!/bin/sh\necho 'permission denied' >&2\nexit 1\n", encoding="utf-8")
            bad_crontab.chmod(bad_crontab.stat().st_mode | stat.S_IXUSR)
            with self.assertRaises(RuntimeError):
                claude_once.read_crontab(str(bad_crontab))


if __name__ == "__main__":
    unittest.main(verbosity=2)
