#!/usr/bin/env python3
"""Unit and integration tests for scripts/codex-once.py."""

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


SCRIPT_PATH = Path(__file__).resolve().parent / "codex-once.py"
SPEC = importlib.util.spec_from_file_location("codex_once", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
codex_once = importlib.util.module_from_spec(SPEC)
sys.modules["codex_once"] = codex_once
SPEC.loader.exec_module(codex_once)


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
    def test_real_codex_cli_utc_and_la_messages(self):
        now = datetime(2026, 11, 15, 7, 10, 0, tzinfo=timezone.utc)  # 2026-11-14 23:10 PST
        msg_utc = (
            "ERROR: You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
            "visit https://chatgpt.com/settings/usage to purchase more credits or try again at Nov 16th, 2026 2:36 AM."
        )
        p_utc = codex_once.parse_reset_time(msg_utc, now_utc=now, default_tz="UTC")
        self.assertIsNotNone(p_utc)
        assert p_utc is not None
        self.assertEqual(p_utc.dt_utc, datetime(2026, 11, 16, 2, 36, 0, tzinfo=timezone.utc))
        self.assertTrue(p_utc.has_explicit_date)

        msg_la = (
            "ERROR: You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
            "visit https://chatgpt.com/settings/usage to purchase more credits or try again at Nov 15th, 2026 6:36 PM."
        )
        p_la = codex_once.parse_reset_time(msg_la, now_utc=now, default_tz="America/Los_Angeles")
        self.assertIsNotNone(p_la)
        assert p_la is not None
        self.assertEqual(p_la.dt_utc, datetime(2026, 11, 16, 2, 36, 0, tzinfo=timezone.utc))
        self.assertTrue(p_la.has_explicit_date)

    def test_codex_same_day_and_try_again_later(self):
        now = datetime(2026, 11, 15, 20, 0, 0, tzinfo=timezone.utc)  # 2026-11-15 12:00 PST
        same_day_msg = (
            "You’ve hit your usage limit for gpt-6-luna. Switch to another model now, "
            "or try again at 6:36 PM."
        )
        p_same = codex_once.parse_reset_time(same_day_msg, now_utc=now, default_tz="America/Los_Angeles")
        self.assertIsNotNone(p_same)
        assert p_same is not None
        self.assertEqual(p_same.dt_utc, datetime(2026, 11, 16, 2, 36, 0, tzinfo=timezone.utc))
        self.assertFalse(p_same.has_explicit_date)

        later_msg = "You’ve hit your usage limit. Try again later."
        self.assertIsNone(codex_once.parse_reset_time(later_msg, now_utc=now))

    def test_boundary_skew_does_not_roll_to_tomorrow(self):
        # At 18:37:05 PST, if Codex says "try again at 6:36 PM.", keep today 18:36:00 (delta = -65s)
        now_65s = datetime(2026, 11, 15, 18, 37, 5, tzinfo=LA_TZ).astimezone(timezone.utc)
        parsed = codex_once.parse_reset_time("You’ve hit your usage limit. Try again at 6:36 PM.", now_utc=now_65s)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.dt_utc, datetime(2026, 11, 16, 2, 36, 0, tzinfo=timezone.utc))

        # At 20:00:00 PST (> 1 hour past 6:36 PM), 6:36 PM without date means tomorrow
        now_later = datetime(2026, 11, 15, 20, 0, 0, tzinfo=LA_TZ).astimezone(timezone.utc)
        parsed_tomorrow = codex_once.parse_reset_time("Try again at 6:36 PM.", now_utc=now_later)
        self.assertIsNotNone(parsed_tomorrow)
        assert parsed_tomorrow is not None
        self.assertEqual(parsed_tomorrow.dt_utc, datetime(2026, 11, 17, 2, 36, 0, tzinfo=timezone.utc))

    def test_explicit_dates_weekdays_and_relative(self):
        now = datetime(2026, 11, 15, 7, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            codex_once.parse_reset_time("try again in 1 minute 30 seconds", now_utc=now).dt_utc,
            datetime(2026, 11, 15, 7, 1, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            codex_once.parse_reset_time("try again at Nov 15th, 2026 6:36 PM UTC.", now_utc=now).dt_utc,
            datetime(2026, 11, 15, 18, 36, 0, tzinfo=timezone.utc),
        )
        # Earlier "try again" without "at/on" and trailing sentence after period must not break parsing
        tricky = (
            "Please try again when quota refreshes or try again at Nov 15th, 2026 6:36 PM. "
            "Visit https://chatgpt.com/settings/usage for details."
        )
        self.assertEqual(
            codex_once.parse_reset_time(tricky, now_utc=now, default_tz="America/Los_Angeles").dt_utc,
            datetime(2026, 11, 16, 2, 36, 0, tzinfo=timezone.utc),
        )


class ClassifyResultTests(unittest.TestCase):
    def test_classify_real_codex_jsonl_rate_limit(self):
        raw_stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "01a1de0c-e4f0-7d91-bbec-f0f627b1f641"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({
                "type": "error",
                "message": (
                    "You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
                    "visit https://chatgpt.com/settings/usage to purchase more credits or try again at Nov 15th, 2026 6:36 PM."
                ),
            }),
            json.dumps({
                "type": "turn.failed",
                "error": {
                    "message": (
                        "You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
                        "visit https://chatgpt.com/settings/usage to purchase more credits or try again at Nov 15th, 2026 6:36 PM."
                    )
                },
            }),
        ])
        raw_stderr = (
            "Reading additional input from stdin...\n"
            "warning: Codex's Linux sandbox uses bubblewrap and needs access to create user namespaces.\n"
        )
        out = codex_once.classify_codex_result(1, raw_stdout, raw_stderr)
        self.assertEqual(out.kind, "rate_limited")
        self.assertIn("Nov 15th, 2026 6:36 PM", out.message)
        # Ensure duplicate error lines were deduplicated
        self.assertEqual(out.message.count("Nov 15th, 2026 6:36 PM"), 1)

    def test_classify_success_transient_auth_fatal(self):
        ok_stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "01a1bee7-5262-7df0-a508-13fb142786f7"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "Hi! How can I help?"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3000, "output_tokens": 10}}),
        ])
        raw_stderr = (
            "Reading additional input from stdin...\n"
            "warning: Codex's Linux sandbox uses bubblewrap and needs access to create user namespaces.\n"
        )
        out_ok = codex_once.classify_codex_result(0, ok_stdout, raw_stderr)
        self.assertEqual(out_ok.kind, "succeeded")
        self.assertEqual(out_ok.message, "Hi! How can I help?")
        self.assertEqual(out_ok.usage, {"input_tokens": 3000, "output_tokens": 10})

        self.assertEqual(codex_once.classify_codex_result(124, "", "").kind, "transient_error")
        self.assertEqual(codex_once.classify_codex_result(1, "", "stream disconnected before completion").kind, "transient_error")
        self.assertEqual(codex_once.classify_codex_result(1, "", "Not logged in").kind, "auth_error")
        self.assertEqual(codex_once.classify_codex_result(2, "", "error: unexpected argument '--bad' found").kind, "fatal_error")

        # Mid-turn transient reconnect error event followed by turn.completed and returncode 0 -> succeeded
        reconnect_stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "01a1bee7-5262-7df0-a508-13fb142786f7"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "error", "message": "Reconnecting... 1/5 (stream disconnected before completion)"}),
            json.dumps({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "Hello!"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 120, "output_tokens": 4}}),
        ])
        out_reconn = codex_once.classify_codex_result(0, reconnect_stdout, "")
        self.assertEqual(out_reconn.kind, "succeeded")
        self.assertEqual(out_reconn.message, "Hello!")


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
            codex_once.install_cron_block(
                script_path=SCRIPT_PATH,
                state_dir=tmp / "state",
                codex_bin="/home/zihaod/.local/bin/codex",
                crontab_bin=str(crontab_bin),
            )
            after_install = store.read_text(encoding="utf-8")
            self.assertIn("# BEGIN claude-warmup\n0 15 * * *", after_install)
            self.assertIn("# BEGIN codex-warmup\n0 15 * * *", after_install)
            self.assertIn("# BEGIN codex-warmup-once\n* * * * *", after_install)

            codex_once.install_cron_block(
                script_path=SCRIPT_PATH,
                state_dir=tmp / "state",
                codex_bin="/home/zihaod/.local/bin/codex",
                crontab_bin=str(crontab_bin),
            )
            self.assertEqual(store.read_text(encoding="utf-8").count("# BEGIN codex-warmup-once"), 1)

            removed = codex_once.remove_cron_block(crontab_bin=str(crontab_bin))
            self.assertTrue(removed)
            self.assertEqual(store.read_text(encoding="utf-8"), existing)

    def test_end_to_end_1min_after_reset_boundary_retry_and_success(self):
        # Reset is at 2026-11-15 18:36:00 PST (2026-11-16 02:36:00 UTC)
        # Scheduled 1min + 3s after reset -> 2026-11-15 18:37:03 PST
        reset_dt = datetime(2026, 11, 15, 18, 36, 0, tzinfo=LA_TZ)
        target_epoch = reset_dt.timestamp() + 60 + 3
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            state_dir.mkdir()
            crontab_bin, store = make_fake_crontab(tmp, "# keep me\n0 15 * * * existing-job\n")
            codex_once.install_cron_block(
                script_path=SCRIPT_PATH,
                state_dir=state_dir,
                codex_bin="/usr/bin/env",
                crontab_bin=str(crontab_bin),
            )
            codex_once.atomic_write_json(
                state_dir / "state.json",
                {
                    "status": "pending",
                    "timezone": "America/Los_Angeles",
                    "next_run_epoch": target_epoch,
                    "buffer_seconds": 3,
                    "post_reset_delay_seconds": 60,
                    "model": "gpt-6-luna",
                    "prompt": "hello",
                    "effort": "low",
                    "workdir": "/tmp",
                    "sandbox": "read-only",
                    "approval_policy": "never",
                    "codex_bin": "/usr/bin/env",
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
                    # At 18:37:03 -> still says try again at Nov 15th, 2026 6:36 PM (candidate_target 18:37:03 <= now -> boundary retry 10s)
                    return codex_once.CodexOutcome(
                        kind="rate_limited",
                        message="You’ve hit your usage limit. Try again at Nov 15th, 2026 6:36 PM.",
                    )
                if calls == 2:
                    # At 18:37:13 -> says try again at Nov 15th, 2026 6:40 PM (-> scheduled for 18:41:03, >75s away so exits)
                    return codex_once.CodexOutcome(
                        kind="rate_limited",
                        message="You’ve hit your usage limit. Try again at Nov 15th, 2026 6:40 PM.",
                    )
                return codex_once.CodexOutcome(
                    kind="succeeded",
                    message="Hello! How can I help?",
                    usage={"input_tokens": 3000, "output_tokens": 8},
                )

            # Tick 1: at 18:36:01 (62s before 18:37:03) -> does nothing
            clock = FakeClock(reset_dt.timestamp() + 1)
            rc = codex_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=fake_invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 0)

            # Tick 2: at 18:37:01 -> sleeps 2s -> attempt 1 at 18:37:03 (boundary 10s sleep) -> attempt 2 at 18:37:13 (reschedules to 18:41:03)
            clock.now = target_epoch - 2
            rc = codex_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=fake_invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 2)
            self.assertEqual(clock.sleeps, [2.0, 10.0])
            st = codex_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "pending")
            expected_1841 = datetime(2026, 11, 15, 18, 41, 3, tzinfo=LA_TZ).timestamp()
            self.assertEqual(st["next_run_epoch"], expected_1841)

            # Tick 3: at 18:41:01 -> sleeps 2s -> succeeds -> cleans cron
            clock.now = expected_1841 - 2
            rc = codex_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=fake_invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 3)
            st = codex_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "succeeded")
            self.assertNotIn("codex-warmup-once", store.read_text(encoding="utf-8"))
            self.assertIn("0 15 * * * existing-job", store.read_text(encoding="utf-8"))

    def test_boundary_637pm_at_183705_and_presleep_does_not_eat_inline_budget(self):
        # At 18:37:05 PST, if Codex says "try again at 6:37 PM." with post_reset_delay_seconds=60,
        # parsed_epoch (18:37:00) <= now_epoch (18:37:05), so it must do a 10s boundary retry (18:37:15),
        # NOT jump to 18:38:03. Also verify 55s pre-sleep does not reduce the 75s inline retry budget.
        reset_dt = datetime(2026, 11, 15, 18, 36, 0, tzinfo=LA_TZ)
        target_epoch = reset_dt.timestamp() + 60 + 3  # 18:37:03
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            state_dir.mkdir()
            crontab_bin, _ = make_fake_crontab(tmp, "")
            codex_once.atomic_write_json(
                state_dir / "state.json",
                {
                    "status": "pending",
                    "timezone": "America/Los_Angeles",
                    "next_run_epoch": target_epoch,
                    "buffer_seconds": 3,
                    "post_reset_delay_seconds": 60,
                    "model": "gpt-6-luna",
                    "prompt": "hello",
                    "effort": "low",
                    "workdir": "/tmp",
                    "codex_bin": "/usr/bin/env",
                    "attempts": 0,
                },
            )
            # Start 55s before target_epoch (within 58s pre_sleep_seconds)
            clock = FakeClock(target_epoch - 55)
            calls = 0

            def invoker(**kwargs):
                nonlocal calls
                calls += 1
                clock.now += 2  # simulate 2s request latency (18:37:05 on call 1)
                if calls <= 3:
                    return codex_once.CodexOutcome(
                        kind="rate_limited",
                        message="You’ve hit your usage limit. Try again at 6:37 PM.",
                    )
                return codex_once.CodexOutcome(kind="succeeded", message="Hello!")

            rc = codex_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, 4)
            # Pre-sleep 55s + 3 inline boundary retries (10s, 20s, 30s = 60s <= 75s budget) all succeeded in one run!
            self.assertEqual(clock.sleeps, [55.0, 10.0, 20.0, 30.0])
            self.assertEqual(codex_once.read_json(state_dir / "state.json")["status"], "succeeded")

    def test_schedule_from_probe_and_at_with_post_reset_delay(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            crontab_bin, store = make_fake_crontab(tmp, "")
            fake_codex = tmp / "codex"
            fake_codex.write_text(
                """#!/usr/bin/env python3
import json, sys
print(json.dumps({"type": "error", "message": "You’ve hit your usage limit. Try again at Nov 15th, 2026 6:36 PM."}))
print(json.dumps({"type": "turn.failed", "error": {"message": "You’ve hit your usage limit. Try again at Nov 15th, 2026 6:36 PM."}}))
sys.exit(1)
""",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

            parser = codex_once.build_parser()
            args = parser.parse_args([
                "schedule",
                "--from-probe",
                "--tz", "America/Los_Angeles",
                "--codex-bin", str(fake_codex),
                "--state-dir", str(state_dir),
            ])
            rc = codex_once.cmd_schedule(args, crontab_bin=str(crontab_bin))
            self.assertEqual(rc, 0)
            st = codex_once.read_json(state_dir / "state.json")
            self.assertEqual(st["reset_timestamp_iso"], "2026-11-15T18:36:00-08:00 (2026-11-16T02:36:00Z)")
            self.assertEqual(st["scheduled_for_iso"], "2026-11-15T18:37:00-08:00 (2026-11-16T02:37:00Z)")
            self.assertEqual(st["next_run_iso"], "2026-11-15T18:37:03-08:00 (2026-11-16T02:37:03Z)")
            self.assertEqual(st["post_reset_delay_seconds"], 60)
            self.assertEqual(st["buffer_seconds"], 3)
            self.assertIn("# BEGIN codex-warmup-once", store.read_text(encoding="utf-8"))

    def test_transient_recovery_auth_abort_and_crontab_error_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            state_dir.mkdir()
            crontab_bin, store = make_fake_crontab(tmp, "0 15 * * * keep\n")
            codex_once.install_cron_block(
                script_path=SCRIPT_PATH,
                state_dir=state_dir,
                codex_bin="/usr/bin/env",
                crontab_bin=str(crontab_bin),
            )
            clock = FakeClock(1794796623.0)
            codex_once.atomic_write_json(
                state_dir / "state.json",
                {
                    "status": "pending",
                    "timezone": "America/Los_Angeles",
                    "next_run_epoch": clock.now,
                    "buffer_seconds": 3,
                    "model": "gpt-6-luna",
                    "prompt": "hello",
                    "effort": "low",
                    "workdir": "/tmp",
                    "codex_bin": "/usr/bin/env",
                    "attempts": 0,
                    "max_auth_errors": 2,
                },
            )
            seq = [
                codex_once.CodexOutcome(kind="transient_error", message="503 Service Unavailable", api_error_status=503),
                codex_once.CodexOutcome(kind="auth_error", message="Not logged in", api_error_status=401),
                codex_once.CodexOutcome(kind="auth_error", message="Not logged in", api_error_status=401),
                codex_once.CodexOutcome(kind="auth_error", message="Not logged in", api_error_status=401),
            ]
            idx = 0

            def invoker(**kwargs):
                nonlocal idx
                res = seq[idx]
                idx += 1
                return res

            rc1 = codex_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc1, 0)
            st = codex_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "pending")
            self.assertEqual(st["transient_errors"], 1)
            self.assertEqual(st["auth_errors"], 2)

            clock.now = st["next_run_epoch"]
            rc2 = codex_once.run_once(
                state_dir,
                crontab_bin=str(crontab_bin),
                invoker=invoker,
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc2, 1)
            st = codex_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "failed")
            self.assertNotIn("codex-warmup-once", store.read_text(encoding="utf-8"))
            self.assertIn("0 15 * * * keep", store.read_text(encoding="utf-8"))

            bad_crontab = tmp / "bad_crontab"
            bad_crontab.write_text("#!/bin/sh\necho 'permission denied' >&2\nexit 1\n", encoding="utf-8")
            bad_crontab.chmod(bad_crontab.stat().st_mode | stat.S_IXUSR)
            with self.assertRaises(RuntimeError):
                codex_once.read_crontab(str(bad_crontab))

    def test_real_subprocess_fake_codex_timeout_and_flock(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = tmp / "state"
            state_dir.mkdir()
            fake_codex = tmp / "codex"
            counter_file = tmp / "calls.txt"
            fake_codex.write_text(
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
sys.stderr.write("Reading additional input from stdin...\\n")
if n == 1:
    print(json.dumps({{"type": "error", "message": "You’ve hit your usage limit. Try again in 1 second."}}))
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "You’ve hit your usage limit. Try again in 1 second."}}}}))
    sys.exit(1)
print(json.dumps({{"type": "item.completed", "item": {{"id": "1", "type": "agent_message", "text": "Hello!"}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 100, "output_tokens": 5}}}}))
""",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

            crontab_bin, _ = make_fake_crontab(tmp, "")
            now_epoch = time.time()
            codex_once.atomic_write_json(
                state_dir / "state.json",
                {
                    "status": "pending",
                    "timezone": "America/Los_Angeles",
                    "next_run_epoch": now_epoch - 1,
                    "buffer_seconds": 0,
                    "post_reset_delay_seconds": 60,
                    "model": "gpt-6-luna",
                    "prompt": "hello",
                    "effort": "low",
                    "workdir": str(tmp),
                    "sandbox": "read-only",
                    "approval_policy": "never",
                    "codex_bin": str(fake_codex),
                    "timeout_seconds": 10,
                    "attempts": 0,
                },
            )
            rc = codex_once.run_once(state_dir, crontab_bin=str(crontab_bin))
            self.assertEqual(rc, 0)
            st = codex_once.read_json(state_dir / "state.json")
            self.assertEqual(st["status"], "succeeded")
            self.assertEqual(st["attempts"], 2)

            # Timeout kills hung process promptly
            t0 = time.monotonic()
            out_hang = codex_once.invoke_codex(
                codex_bin=str(fake_codex),
                model="gpt-6-luna",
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
            slow_codex = tmp / "slow_codex"
            slow_codex.write_text(
                """#!/usr/bin/env python3
import json, time
time.sleep(0.5)
print(json.dumps({"type": "item.completed", "item": {"id": "1", "type": "agent_message", "text": "ok"}}))
""",
                encoding="utf-8",
            )
            slow_codex.chmod(slow_codex.stat().st_mode | stat.S_IXUSR)
            state_dir2 = tmp / "state2"
            state_dir2.mkdir()
            codex_once.atomic_write_json(
                state_dir2 / "state.json",
                {
                    "status": "pending",
                    "timezone": "America/Los_Angeles",
                    "next_run_epoch": time.time() - 1,
                    "buffer_seconds": 0,
                    "model": "gpt-6-luna",
                    "prompt": "hello",
                    "effort": "low",
                    "workdir": str(tmp),
                    "codex_bin": str(slow_codex),
                    "attempts": 0,
                },
            )
            results: list[int] = []
            t1 = threading.Thread(target=lambda: results.append(codex_once.run_once(state_dir2, crontab_bin=str(crontab_bin))))
            t2 = threading.Thread(target=lambda: results.append(codex_once.run_once(state_dir2, crontab_bin=str(crontab_bin))))
            t1.start()
            time.sleep(0.05)
            t2.start()
            t1.join()
            t2.join()
            self.assertEqual(results, [0, 0])
            self.assertEqual(codex_once.read_json(state_dir2 / "state.json")["attempts"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
