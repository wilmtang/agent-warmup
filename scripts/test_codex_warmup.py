#!/usr/bin/env python3
"""Unit and integration tests for scripts/codex-warmup.py, warmup.sh, and install-cron.sh."""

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
WARMUP_PY = SCRIPTS_DIR / "codex-warmup.py"
WARMUP_SH = SCRIPTS_DIR / "warmup.sh"
INSTALL_SH = SCRIPTS_DIR / "install-cron.sh"

SPEC = importlib.util.spec_from_file_location("codex_warmup", WARMUP_PY)
assert SPEC is not None and SPEC.loader is not None
codex_warmup = importlib.util.module_from_spec(SPEC)
sys.modules["codex_warmup"] = codex_warmup
SPEC.loader.exec_module(codex_warmup)

sys.path.insert(0, str(SCRIPTS_DIR))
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


class ParseResetDurationTests(unittest.TestCase):
    def test_relative_duration_with_conjunctions(self):
        now = datetime(2026, 12, 13, 17, 2, 0, tzinfo=LA_TZ).astimezone(timezone.utc)
        p1 = codex_core.parse_reset_time("try again in 4 hours and 12 minutes.", now_utc=now)
        self.assertIsNotNone(p1)
        assert p1 is not None
        self.assertEqual((p1.dt_utc - now).total_seconds(), 4 * 3600 + 12 * 60)
        self.assertTrue(p1.is_relative)

        p2 = codex_core.parse_reset_time("resets in 1 day, 2 hours, and 5 minutes", now_utc=now)
        self.assertIsNotNone(p2)
        assert p2 is not None
        self.assertEqual((p2.dt_utc - now).total_seconds(), 86400 + 2 * 3600 + 5 * 60)

    def test_evening_reset_parsed_in_cron_timezone(self):
        now = datetime(2026, 12, 13, 17, 2, 1, tzinfo=LA_TZ).astimezone(timezone.utc)
        msg = (
            "ERROR: You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
            "visit https://chatgpt.com/settings/usage to purchase more credits or try again at 8:53 PM."
        )
        parsed = codex_core.parse_reset_time(msg, now_utc=now, default_tz="America/Los_Angeles")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.dt_utc, datetime(2026, 12, 13, 20, 53, 0, tzinfo=LA_TZ).astimezone(timezone.utc))

    def test_dst_fallback_and_spring_forward_edge_cases(self):
        # Fall-back 2026-11-01 in America/Los_Angeles: 01:00..01:59 repeats (fold=0 PDT, fold=1 PST).
        now_pst_fold1 = datetime(2026, 11, 1, 9, 15, 0, tzinfo=timezone.utc)  # 01:15 PST (fold=1)
        p_fold1 = codex_core.parse_reset_time("try again at 1:30 AM.", now_utc=now_pst_fold1, default_tz="America/Los_Angeles")
        self.assertIsNotNone(p_fold1)
        assert p_fold1 is not None
        self.assertEqual(p_fold1.dt_utc, datetime(2026, 11, 1, 9, 30, 0, tzinfo=timezone.utc))

        now_pdt_fold0 = datetime(2026, 11, 1, 8, 15, 0, tzinfo=timezone.utc)  # 01:15 PDT (fold=0)
        p_fold0 = codex_core.parse_reset_time("try again at 1:30 AM.", now_utc=now_pdt_fold0, default_tz="America/Los_Angeles")
        assert p_fold0 is not None
        self.assertEqual(p_fold0.dt_utc, datetime(2026, 11, 1, 8, 30, 0, tzinfo=timezone.utc))

        now_pdt_late = datetime(2026, 11, 1, 8, 45, 0, tzinfo=timezone.utc)  # 01:45 PDT (fold=0) -> next 1:30 AM is PST fold=1
        p_fold1_next = codex_core.parse_reset_time("try again at 1:30 AM.", now_utc=now_pdt_late, default_tz="America/Los_Angeles")
        assert p_fold1_next is not None
        self.assertEqual(p_fold1_next.dt_utc, datetime(2026, 11, 1, 9, 30, 0, tzinfo=timezone.utc))

        sched_fold1 = codex_core.parse_schedule_time("01:30", "America/Los_Angeles", now_utc=now_pst_fold1)
        self.assertEqual(sched_fold1, datetime(2026, 11, 1, 9, 30, 0, tzinfo=timezone.utc))

        # Spring-forward 2026-03-08 in America/Los_Angeles: 03:10 PDT (10:10Z), "1:50 AM" (09:50Z, -20m) stays today
        now_spring = datetime(2026, 3, 8, 10, 10, 0, tzinfo=timezone.utc)
        p_spring = codex_core.parse_reset_time("try again at 1:50 AM.", now_utc=now_spring, default_tz="America/Los_Angeles")
        assert p_spring is not None
        self.assertEqual(p_spring.dt_utc, datetime(2026, 3, 8, 9, 50, 0, tzinfo=timezone.utc))

        # Fall-back 2026-11-01 just after fold ends (02:01 PST = 10:01Z): "1:59 AM" is fold=1 (09:59Z, -2m), not +24h
        now_post_fold = datetime(2026, 11, 1, 10, 1, 0, tzinfo=timezone.utc)
        p_post_fold = codex_core.parse_reset_time("try again at 1:59 AM.", now_utc=now_post_fold, default_tz="America/Los_Angeles")
        assert p_post_fold is not None
        self.assertEqual(p_post_fold.dt_utc, datetime(2026, 11, 1, 9, 59, 0, tzinfo=timezone.utc))

        # Spring-forward DST gap 2026-03-08 02:30 in America/Los_Angeles keeps PEP 495 fold=0 (03:30 PDT = 10:30Z)
        now_post_gap = datetime(2026, 3, 8, 10, 35, 0, tzinfo=timezone.utc)  # 03:35 PDT
        p_gap = codex_core.parse_reset_time("try again at 2:30 AM.", now_utc=now_post_gap, default_tz="America/Los_Angeles")
        assert p_gap is not None
        self.assertEqual(p_gap.dt_utc, datetime(2026, 3, 8, 10, 30, 0, tzinfo=timezone.utc))

        now_pre_gap = datetime(2026, 3, 8, 9, 55, 0, tzinfo=timezone.utc)  # 01:55 PST
        sched_gap = codex_core.parse_schedule_time("02:30", "America/Los_Angeles", now_utc=now_pre_gap)
        self.assertEqual(sched_gap, datetime(2026, 3, 8, 10, 30, 0, tzinfo=timezone.utc))

    def test_additional_reset_formats_and_non_matches(self):
        now = datetime(2026, 12, 14, 1, 0, 0, tzinfo=timezone.utc)  # Sunday 2026-12-13 17:00 PST

        p_iso_z = codex_core.parse_reset_time("try again at 2026-12-14T18:37:00Z.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_iso_z is not None
        self.assertEqual(p_iso_z.dt_utc, datetime(2026, 12, 14, 18, 37, 0, tzinfo=timezone.utc))

        p_iso_off = codex_core.parse_reset_time("try again at 2026-12-14T18:37:00+00:00", now_utc=now, default_tz="America/Los_Angeles")
        assert p_iso_off is not None
        self.assertEqual(p_iso_off.dt_utc, datetime(2026, 12, 14, 18, 37, 0, tzinfo=timezone.utc))

        p_multi = codex_core.parse_reset_time("Your limit resets on billing day. Try again at 6:36 PM.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_multi is not None
        self.assertEqual(p_multi.dt_utc, datetime(2026, 12, 14, 2, 36, 0, tzinfo=timezone.utc))

        p_dot_month = codex_core.parse_reset_time("try again at Nov. 15, 2026 6:36 PM.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_dot_month is not None
        self.assertEqual(p_dot_month.dt_utc, datetime(2026, 11, 16, 2, 36, 0, tzinfo=timezone.utc))

        p_next_wd = codex_core.parse_reset_time("try again on next Thursday at 6:36 PM.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_next_wd is not None
        self.assertTrue(p_next_wd.has_explicit_date)
        self.assertEqual(p_next_wd.dt_utc, datetime(2026, 12, 17, 18, 36, 0, tzinfo=LA_TZ).astimezone(timezone.utc))

        p_bare_offset = codex_core.parse_reset_time("try again at 6:36 PM UTC-5", now_utc=now, default_tz="America/Los_Angeles")
        assert p_bare_offset is not None
        self.assertEqual(p_bare_offset.dt_utc, datetime(2026, 12, 14, 23, 36, 0, tzinfo=timezone.utc))

        p_dotted_pm = codex_core.parse_reset_time("try again at 2:42 p.m. on Dec 14.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_dotted_pm is not None
        self.assertEqual(p_dotted_pm.dt_utc, datetime(2026, 12, 14, 14, 42, 0, tzinfo=LA_TZ).astimezone(timezone.utc))

        p_mid_tz = codex_core.parse_reset_time("try again at 6:36 PM UTC on Dec 14.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_mid_tz is not None
        self.assertEqual(p_mid_tz.dt_utc, datetime(2026, 12, 14, 18, 36, 0, tzinfo=timezone.utc))

        p_iso_naive = codex_core.parse_reset_time("try again at 2026-12-20T18:37:00", now_utc=now, default_tz="America/Los_Angeles")
        assert p_iso_naive is not None
        self.assertTrue(p_iso_naive.has_explicit_date)
        self.assertEqual(p_iso_naive.dt_utc, datetime(2026, 12, 20, 18, 37, 0, tzinfo=LA_TZ).astimezone(timezone.utc))

        p_iso_naive_off = codex_core.parse_reset_time("try again at 2026-12-20T18:37:00 UTC-5", now_utc=now, default_tz="America/Los_Angeles")
        assert p_iso_naive_off is not None
        self.assertTrue(p_iso_naive_off.has_explicit_date)
        self.assertEqual(p_iso_naive_off.dt_utc, datetime(2026, 12, 20, 23, 37, 0, tzinfo=timezone.utc))

        p_iso_lower_t = codex_core.parse_reset_time("try again at 2026-12-20t18:37:00", now_utc=now, default_tz="America/Los_Angeles")
        assert p_iso_lower_t is not None
        self.assertTrue(p_iso_lower_t.has_explicit_date)
        self.assertEqual(p_iso_lower_t.dt_utc, datetime(2026, 12, 20, 18, 37, 0, tzinfo=LA_TZ).astimezone(timezone.utc))

        p_iso_colonless = codex_core.parse_reset_time("try again at 2026-12-20t18:37:00+0500", now_utc=now, default_tz="America/Los_Angeles")
        assert p_iso_colonless is not None
        self.assertTrue(p_iso_colonless.has_explicit_date)
        self.assertEqual(p_iso_colonless.dt_utc, datetime(2026, 12, 20, 13, 37, 0, tzinfo=timezone.utc))

        p_paren_note = codex_core.parse_reset_time("try again at (retry-1) 6:36 PM UTC", now_utc=now, default_tz="America/Los_Angeles")
        assert p_paren_note is not None
        self.assertEqual(p_paren_note.dt_utc, datetime(2026, 12, 14, 18, 36, 0, tzinfo=timezone.utc))

        p_est_prose = codex_core.parse_reset_time("try again at 6:36 PM est.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_est_prose is not None
        self.assertEqual(p_est_prose.dt_utc, datetime(2026, 12, 14, 2, 36, 0, tzinfo=timezone.utc))

        p_et = codex_core.parse_reset_time("try again at 6:36 PM ET", now_utc=datetime(2026, 12, 13, 21, 0, 0, tzinfo=timezone.utc), default_tz="America/Los_Angeles")
        assert p_et is not None
        self.assertEqual(p_et.dt_utc, datetime(2026, 12, 13, 23, 36, 0, tzinfo=timezone.utc))

        p_quota_sent = codex_core.parse_reset_time("try again at 2:42 p.m. You used 1/2 quota.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_quota_sent is not None
        self.assertFalse(p_quota_sent.has_explicit_date)
        self.assertEqual(p_quota_sent.dt_utc, datetime(2026, 12, 14, 22, 42, 0, tzinfo=timezone.utc))

        p_attempt_slash = codex_core.parse_reset_time("try again at 6:36 PM (attempt 1/5).", now_utc=now, default_tz="America/Los_Angeles")
        assert p_attempt_slash is not None
        self.assertFalse(p_attempt_slash.has_explicit_date)

        p_quota_suffix = codex_core.parse_reset_time("try again at 6:36 PM (1/5 quota).", now_utc=now, default_tz="America/Los_Angeles")
        assert p_quota_suffix is not None
        self.assertFalse(p_quota_suffix.has_explicit_date)

        p_hash_prefix = codex_core.parse_reset_time("try again at 6:36 PM (retry #1/5).", now_utc=now, default_tz="America/Los_Angeles")
        assert p_hash_prefix is not None
        self.assertFalse(p_hash_prefix.has_explicit_date)

        p_attempt_then_date = codex_core.parse_reset_time("try again at 6:36 PM (attempt 1/5) on 12/20.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_attempt_then_date is not None
        self.assertTrue(p_attempt_then_date.has_explicit_date)
        self.assertEqual(p_attempt_then_date.dt_utc, datetime(2026, 12, 20, 18, 36, 0, tzinfo=LA_TZ).astimezone(timezone.utc))

        p_thu_dot = codex_core.parse_reset_time("try again on Thu. 6:36 PM.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_thu_dot is not None
        self.assertTrue(p_thu_dot.has_explicit_date)
        self.assertEqual(p_thu_dot.dt_utc, datetime(2026, 12, 17, 18, 36, 0, tzinfo=LA_TZ).astimezone(timezone.utc))

        p_thurs_dot = codex_core.parse_reset_time("try again on Thurs. 6:36 PM.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_thurs_dot is not None
        self.assertTrue(p_thurs_dot.has_explicit_date)
        self.assertEqual(p_thurs_dot.dt_utc, datetime(2026, 12, 17, 18, 36, 0, tzinfo=LA_TZ).astimezone(timezone.utc))

        p_pm_dec = codex_core.parse_reset_time("try again at 2:42 p.m. Dec 14.", now_utc=now, default_tz="America/Los_Angeles")
        assert p_pm_dec is not None
        self.assertTrue(p_pm_dec.has_explicit_date)
        self.assertEqual(p_pm_dec.dt_utc, datetime(2026, 12, 14, 14, 42, 0, tzinfo=LA_TZ).astimezone(timezone.utc))

        self.assertEqual(codex_core.classify_codex_result(1, "", "Resets 2 p.m.").kind, "rate_limited")
        self.assertEqual(codex_core.classify_codex_result(1, "", "Resets at 6:36 PM.").kind, "rate_limited")
        self.assertEqual(codex_core.classify_codex_result(1, "", "Resets at 2026-12-20T18:37:00Z").kind, "rate_limited")
        self.assertEqual(codex_core.classify_codex_result(1, "", "Resets at Dec 14, 2026 6:36 PM.").kind, "rate_limited")
        self.assertEqual(codex_core.classify_codex_result(1, "", "Try again on Dec 14 at 6:36 PM.").kind, "rate_limited")

        self.assertEqual(codex_core.classify_codex_result(1, "", "Error: connection reset failed").kind, "transient_error")
        self.assertEqual(codex_core.classify_codex_result(1, "", "Please reset your API key (401 unauthorized)").kind, "auth_error")
        self.assertEqual(codex_core.classify_codex_result(1, "", "Error: resets state on retry").kind, "transient_error")
        self.assertEqual(codex_core.classify_codex_result(1, "", "Connection reset may cause timeout").kind, "transient_error")

        p_compact = codex_core.parse_reset_time("resets in 2h30m", now_utc=now)
        assert p_compact is not None
        self.assertEqual((p_compact.dt_utc - now).total_seconds(), 2 * 3600 + 30 * 60)

        self.assertIsNone(codex_core.parse_reset_time("try again in 2 months", now_utc=now))
        self.assertIsNone(codex_core.parse_reset_time("try again in 5 ms", now_utc=now))

    def test_default_codex_timeout_and_effort_flag(self):
        cfg_default = codex_warmup.config_from_env({})
        self.assertEqual(cfg_default.timeout_seconds, 300)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            args_file = tmp / "argv.json"
            fake_codex = tmp / "codex"
            fake_codex.write_text(
                f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

Path({str(args_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
print(json.dumps({{"type": "item.completed", "item": {{"id": "1", "type": "agent_message", "text": "Hi!"}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 10, "output_tokens": 2}}}}))
""",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

            outcome = codex_core.invoke_codex(
                codex_bin=str(fake_codex),
                model="gpt-6-luna",
                prompt="hi",
                effort="low",
                workdir=str(tmp),
                tz_name="America/Los_Angeles",
                timeout_seconds=10,
            )
            self.assertEqual(outcome.kind, "succeeded")
            argv = json.loads(args_file.read_text(encoding="utf-8"))
            self.assertIn("--effort", argv)
            self.assertEqual(argv[argv.index("--effort") + 1], "low")
            self.assertFalse(any("model_reasoning_effort" in a for a in argv))

            outcome_empty = codex_core.invoke_codex(
                codex_bin=str(fake_codex),
                model="gpt-6-luna",
                prompt="hi",
                effort="  ",
                workdir=str(tmp),
                tz_name="America/Los_Angeles",
                timeout_seconds=10,
            )
            self.assertEqual(outcome_empty.kind, "succeeded")
            argv_empty = json.loads(args_file.read_text(encoding="utf-8"))
            self.assertNotIn("--effort", argv_empty)


class RollingScheduleStateTests(unittest.TestCase):
    def make_config(self, tmp: Path, **overrides) -> codex_warmup.WarmupConfig:
        kwargs = dict(
            model="gpt-6-luna",
            prompt="hi",
            effort="low",
            workdir=str(tmp),
            log_file=tmp / "warmup.log",
            interval_seconds=18060,
            post_reset_delay_seconds=60,
            buffer_seconds=3,
            max_retries=3,
            retry_delay_seconds=60,
            timeout_seconds=120,
            tz_name="America/Los_Angeles",
            block_name="codex-warmup",
            state_dir=tmp / "state",
            codex_bin="/usr/bin/env",
        )
        kwargs.update(overrides)
        return codex_warmup.WarmupConfig(**kwargs)

    def test_limit_reached_adjusts_interval_to_lifted_time_and_reanchors_after_success(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp)
            t_start = datetime(2026, 12, 13, 17, 2, 0, tzinfo=LA_TZ).timestamp()
            clock = FakeClock(t_start)

            # Initialize state scheduled at 17:02:00 PST
            codex_warmup.init_state(cfg, at_str="2026-12-13T17:02:00", time_fn=clock.time)

            calls = 0

            def fake_invoker(**kwargs):
                nonlocal calls
                calls += 1
                self.assertEqual(kwargs["tz_name"], "America/Los_Angeles")
                clock.now += 15  # 15s request latency
                if calls == 1:
                    return codex_core.CodexOutcome(
                        kind="rate_limited",
                        message=(
                            "ERROR: You’ve hit your usage limit. Upgrade to Pro "
                            "(https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage "
                            "to purchase more credits or try again at 8:53 PM."
                        ),
                    )
                return codex_core.CodexOutcome(
                    kind="succeeded",
                    message="Hi! What can I help you with?",
                    usage={"input_tokens": 3612, "output_tokens": 9},
                )

            # Cron tick at 17:02:00 hits limit -> adjusts to 20:54:03 PST (20:53 + 60s + 3s)
            rc1 = codex_warmup.run_rolling(cfg, cron_mode=True, invoker=fake_invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc1, 0)
            self.assertEqual(calls, 1)

            st = codex_core.read_json(cfg.state_dir / "state.json")
            expected_lifted_target = datetime(2026, 12, 13, 20, 54, 3, tzinfo=LA_TZ).timestamp()
            self.assertEqual(st["next_run_epoch"], expected_lifted_target)
            self.assertEqual(st["schedule_reason"], "limit_lifted_adjustment")
            self.assertEqual(st["total_limit_adjustments"], 1)
            self.assertEqual(st["last_adjustment"]["window_kind"], "current-window")

            log_text = cfg.log_file.read_text(encoding="utf-8")
            self.assertIn("Usage limit reached (current-window)", log_text)
            self.assertIn("SCHEDULE ADJUSTMENT: adjusted 5h interval from 2026-12-13T17:02:00-08:00", log_text)
            self.assertIn("to limit-lifted time 2026-12-13T20:54:03-08:00", log_text)
            self.assertIn("limit_lifted=2026-12-13T20:53:00-08:00", log_text)

            # Intermediate cron tick at 19:00:00 does nothing
            clock.now = datetime(2026, 12, 13, 19, 0, 0, tzinfo=LA_TZ).timestamp()
            rc_skip = codex_warmup.run_rolling(cfg, cron_mode=True, invoker=fake_invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc_skip, 0)
            self.assertEqual(calls, 1)

            # Cron tick at 20:54:00 (3s before 20:54:03) sleeps 3s, succeeds at 20:54:18, rolls +5h1m to 01:55:18
            clock.now = expected_lifted_target - 3
            rc2 = codex_warmup.run_rolling(cfg, cron_mode=True, invoker=fake_invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc2, 0)
            self.assertEqual(calls, 2)
            self.assertEqual(clock.sleeps, [3.0])

            st2 = codex_core.read_json(cfg.state_dir / "state.json")
            expected_next_5h = datetime(2026, 12, 14, 1, 55, 18, tzinfo=LA_TZ).timestamp()
            self.assertEqual(st2["next_run_epoch"], expected_next_5h)
            self.assertEqual(st2["schedule_reason"], "rolling_5h")
            self.assertEqual(st2["rate_limit_attempts"], 0)
            self.assertEqual(st2["total_successes"], 1)

    def test_boundary_skew_extended_limit_and_unparseable_rate_limit(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp)
            t0 = datetime(2026, 12, 13, 20, 54, 3, tzinfo=LA_TZ).timestamp()
            clock = FakeClock(t0)
            codex_warmup.init_state(cfg, at_str="2026-12-13T20:54:03", time_fn=clock.time)

            seq = [
                # Boundary skew: 8:53 PM <= 20:54:03 -> 10s inline retry
                codex_core.CodexOutcome(kind="rate_limited", message="You’ve hit your usage limit. Try again at 8:53 PM."),
                # Unparseable: "Try again later." -> 60s inline retry
                codex_core.CodexOutcome(kind="rate_limited", message="You’ve hit your usage limit. Try again later."),
                # Extended multi-day limit: logs extended-window and exits for cron
                codex_core.CodexOutcome(kind="rate_limited", message="You’ve hit your usage limit. Try again at Dec 16th, 2026 4:05 AM."),
            ]
            idx = 0

            def invoker(**kwargs):
                nonlocal idx
                res = seq[idx]
                idx += 1
                clock.now += 1
                return res

            rc = codex_warmup.run_rolling(cfg, cron_mode=True, invoker=invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc, 0)
            self.assertEqual(idx, 2)
            self.assertEqual(clock.sleeps, [10.0])

            st_mid = codex_core.read_json(cfg.state_dir / "state.json")
            self.assertEqual(st_mid["schedule_reason"], "rate_limit_backoff")
            self.assertEqual(st_mid["next_run_epoch"], clock.now + 120)

            # Next cron tick picks up Call 3 (extended multi-day limit)
            clock.now = st_mid["next_run_epoch"]
            rc2 = codex_warmup.run_rolling(cfg, cron_mode=True, invoker=invoker, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc2, 0)
            self.assertEqual(idx, 3)

            st = codex_core.read_json(cfg.state_dir / "state.json")
            expected_dec16 = datetime(2026, 12, 16, 4, 6, 3, tzinfo=LA_TZ).timestamp()
            self.assertEqual(st["next_run_epoch"], expected_dec16)
            self.assertEqual(st["last_adjustment"]["window_kind"], "extended-window")

            log_text = cfg.log_file.read_text(encoding="utf-8")
            self.assertIn("SCHEDULE ADJUSTMENT: boundary retry #1", log_text)
            self.assertIn("SCHEDULE ADJUSTMENT: unparseable reset time", log_text)
            self.assertIn("Usage limit reached (extended-window)", log_text)

    def test_transient_cooldown_preserves_rolling_schedule_and_corrupt_state_recovers(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp, max_retries=1, retry_delay_seconds=100)
            t0 = datetime(2026, 12, 13, 12, 0, 0, tzinfo=LA_TZ).timestamp()
            clock = FakeClock(t0)

            cfg.state_dir.mkdir(parents=True)
            (cfg.state_dir / "state.json").write_text("{corrupt json", encoding="utf-8")

            def fail_transient(**kwargs):
                return codex_core.CodexOutcome(kind="transient_error", message="503 Service Unavailable")

            # Attempt 1 (<= max_retries=1) -> transient_retry (+100s)
            rc1 = codex_warmup.run_rolling(cfg, cron_mode=True, invoker=fail_transient, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc1, 0)
            st1 = codex_core.read_json(cfg.state_dir / "state.json")
            self.assertEqual(st1["schedule_reason"], "transient_retry")
            self.assertEqual(st1["next_run_epoch"], t0 + 100)

            # Attempt 2 (> max_retries=1) -> cools down to +interval_seconds instead of killing schedule
            clock.now = st1["next_run_epoch"]
            rc2 = codex_warmup.run_rolling(cfg, cron_mode=True, invoker=fail_transient, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc2, 0)
            st2 = codex_core.read_json(cfg.state_dir / "state.json")
            self.assertEqual(st2["schedule_reason"], "rolling_5h_after_transient_cooldown")
            self.assertEqual(st2["next_run_epoch"], clock.now + cfg.interval_seconds)

            log_text = cfg.log_file.read_text(encoding="utf-8")
            self.assertIn("WARN: state file", log_text)
            self.assertIn("cooling down to next 5h rolling slot", log_text)

    def test_log_rotation_and_flock_concurrency(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp)
            cfg.log_file.write_bytes(b"x" * (codex_warmup.DEFAULT_LOG_ROTATE_BYTES + 10))
            t0 = datetime(2026, 12, 13, 12, 0, 0, tzinfo=LA_TZ).timestamp()

            # Far-future run in cron_mode must NOT rotate log
            codex_warmup.init_state(cfg, at_str="2026-12-13T18:00:00", time_fn=lambda: t0)
            rc_skip = codex_warmup.run_rolling(cfg, cron_mode=True, time_fn=lambda: t0)
            self.assertEqual(rc_skip, 0)
            self.assertFalse(cfg.log_file.with_name("warmup.log.1").exists())

            # Due run rotates >1 MiB log before logging
            codex_warmup.init_state(cfg, at_str="2026-12-13T12:00:00", time_fn=lambda: t0)
            rc_run = codex_warmup.run_rolling(
                cfg,
                cron_mode=True,
                invoker=lambda **kw: codex_core.CodexOutcome(kind="succeeded", message="ok"),
                time_fn=lambda: t0,
            )
            self.assertEqual(rc_run, 0)
            self.assertTrue(cfg.log_file.with_name("warmup.log.1").exists())
            self.assertLess(cfg.log_file.stat().st_size, 4096)

    def test_auth_fatal_cooldown_and_flock_concurrency(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp, retry_delay_seconds=60)
            t0 = datetime(2026, 12, 13, 12, 0, 0, tzinfo=LA_TZ).timestamp()
            clock = FakeClock(t0)

            # Auth error retries then cools down to +interval_seconds
            codex_warmup.init_state(cfg, at_str="2026-12-13T12:00:00", time_fn=clock.time)
            auth_fail = lambda **kw: codex_core.CodexOutcome(kind="auth_error", message="Not logged in", api_error_status=401)
            for expected_attempt in range(1, codex_core.DEFAULT_MAX_AUTH_ERRORS + 1):
                clock.now = codex_core.read_json(cfg.state_dir / "state.json")["next_run_epoch"]
                rc = codex_warmup.run_rolling(cfg, cron_mode=True, inline_budget_seconds=0, invoker=auth_fail, sleep_fn=clock.sleep, time_fn=clock.time)
                self.assertEqual(rc, 0)
                st = codex_core.read_json(cfg.state_dir / "state.json")
                self.assertEqual(st["schedule_reason"], "auth_retry")
                self.assertEqual(st["auth_errors"], expected_attempt)

            clock.now = codex_core.read_json(cfg.state_dir / "state.json")["next_run_epoch"]
            rc_auth_cd = codex_warmup.run_rolling(cfg, cron_mode=True, inline_budget_seconds=0, invoker=auth_fail, sleep_fn=clock.sleep, time_fn=clock.time)
            self.assertEqual(rc_auth_cd, 1)
            st_cd = codex_core.read_json(cfg.state_dir / "state.json")
            self.assertEqual(st_cd["schedule_reason"], "rolling_5h_after_auth_cooldown")
            self.assertEqual(st_cd["next_run_epoch"], clock.now + cfg.interval_seconds)

            # Fatal error returns 1 and cools down
            rc_fatal = codex_warmup.run_rolling(
                cfg,
                cron_mode=False,
                invoker=lambda **kw: codex_core.CodexOutcome(kind="fatal_error", message="unexpected argument"),
                sleep_fn=clock.sleep,
                time_fn=clock.time,
            )
            self.assertEqual(rc_fatal, 1)
            st_fatal = codex_core.read_json(cfg.state_dir / "state.json")
            self.assertEqual(st_fatal["schedule_reason"], "fatal_cooldown")

            # Concurrency flock check: manual run returns 1 while lock is held, cron run returns 0
            cfg2 = self.make_config(tmp / "c2")
            now_epoch = time.time()
            codex_warmup.init_state(cfg2, force_now=True, time_fn=lambda: now_epoch)
            entered = threading.Event()
            release = threading.Event()

            def slow_invoker(**kw):
                entered.set()
                release.wait(timeout=2.0)
                return codex_core.CodexOutcome(kind="succeeded", message="ok")

            res_holder: list[int] = []
            t_main = threading.Thread(target=lambda: res_holder.append(codex_warmup.run_rolling(cfg2, cron_mode=True, invoker=slow_invoker)))
            t_main.start()
            self.assertTrue(entered.wait(timeout=2.0))
            rc_concurrent_cron = codex_warmup.run_rolling(cfg2, cron_mode=True)
            rc_concurrent_manual = codex_warmup.run_rolling(cfg2, cron_mode=False)
            release.set()
            t_main.join()
            self.assertEqual(res_holder, [0])
            self.assertEqual(rc_concurrent_cron, 0)
            self.assertEqual(rc_concurrent_manual, 1)

    def test_boundary_backoff_no_duplicate_60_and_stale_counter_reset(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self.make_config(tmp)
            t0 = datetime(2026, 12, 13, 18, 37, 0, tzinfo=LA_TZ).timestamp()
            state = codex_warmup.default_state(t0, cfg.tz_name, "rolling_5h")

            observed_delays: list[int] = []
            for i in range(7):
                now_step = t0 + 5 + i
                codex_warmup.apply_outcome_to_state(
                    outcome=codex_core.CodexOutcome(kind="rate_limited", message="Try again at 6:37 PM."),
                    state=state,
                    now_after=now_step,
                    config=cfg,
                    cron_mode=True,
                )
                observed_delays.append(int(round(state["next_run_epoch"] - now_step)))

            self.assertEqual(observed_delays, [10, 20, 30, 60, 120, 300, 600])

            # set_next_run and init_state --at/--now must reset stale retry counters
            state["transient_errors"] = 4
            state["auth_errors"] = 2
            state["boundary_retries"] = 5
            codex_core.atomic_write_json(cfg.state_dir / "state.json", state)
            st_reset = codex_warmup.set_next_run(cfg, "2099-01-01T07:00:00", time_fn=lambda: t0)
            self.assertEqual(st_reset["transient_errors"], 0)
            self.assertEqual(st_reset["auth_errors"], 0)
            self.assertEqual(st_reset["boundary_retries"], 0)

            # Corrupt state in get_status returns state_error cleanly
            (cfg.state_dir / "state.json").write_text("{bad", encoding="utf-8")
            status = codex_warmup.get_status(cfg, crontab_bin="true")
            self.assertIsNone(status["state"])
            self.assertIn("state_error", status)

            # Unclosed BEGIN marker in filter_cron_lines preserves trailing blocks
            unclosed = "# BEGIN codex-warmup\n* * * * * broken\n# BEGIN claude-warmup\n0 15 * * * keep\n# END claude-warmup\n"
            kept = codex_core.filter_cron_lines(unclosed, "codex-warmup")
            self.assertIn("# BEGIN claude-warmup", kept)

            # Missing codex binary and missing workdir handled inside run_rolling cleanly
            cfg_missing = self.make_config(tmp / "missing", codex_bin=str(tmp / "nope"))
            rc_missing = codex_warmup.run_rolling(cfg_missing, cron_mode=True, time_fn=lambda: t0)
            self.assertEqual(rc_missing, 1)
            self.assertIn("Configured codex binary not found", cfg_missing.log_file.read_text(encoding="utf-8"))

            cfg_bad_dir = self.make_config(tmp / "baddir", workdir=str(tmp / "no_such_dir"))
            rc_bad_dir = codex_warmup.run_rolling(cfg_bad_dir, cron_mode=True, time_fn=lambda: t0)
            self.assertEqual(rc_bad_dir, 1)
            self.assertIn("CODEX_WORKDIR does not exist", cfg_bad_dir.log_file.read_text(encoding="utf-8"))

            # get_status with missing or failing crontab binary does not crash
            st_no_cron = codex_warmup.get_status(cfg_missing, crontab_bin="/nonexistent/crontab")
            self.assertFalse(st_no_cron["cron_installed"])

            bad_cb_dir = tmp / "bad_crontab_dir"
            bad_cb_dir.mkdir()
            bad_cb = bad_cb_dir / "crontab"
            bad_cb.write_text("#!/bin/sh\necho 'permission denied' >&2\nexit 1\n", encoding="utf-8")
            bad_cb.chmod(bad_cb.stat().st_mode | stat.S_IXUSR)
            st_fail_cron = codex_warmup.get_status(cfg_missing, crontab_bin=str(bad_cb))
            self.assertFalse(st_fail_cron["cron_installed"])

            # init_state --at "" raises ValueError; null and non-finite next_run_epoch recover cleanly
            with self.assertRaises(ValueError):
                codex_warmup.init_state(cfg, at_str="", time_fn=lambda: t0)

            self.assertFalse(codex_warmup._valid_epoch(float("nan")))
            self.assertFalse(codex_warmup._valid_epoch(float("inf")))

            codex_core.atomic_write_json(cfg.state_dir / "state.json", {"next_run_epoch": None})
            recovered, persisted = codex_warmup.load_or_init_state(cfg.state_dir / "state.json", now_epoch=t0, tz_name=cfg.tz_name)
            self.assertTrue(persisted)
            self.assertEqual(recovered["next_run_epoch"], t0)

            # Relative CODEX_BIN resolves against base_dir and does not fall back to caller CWD
            base_dir = tmp / "base_scripts"
            (base_dir / "bin").mkdir(parents=True)
            rel_bin = base_dir / "bin" / "codex"
            rel_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            rel_bin.chmod(rel_bin.stat().st_mode | stat.S_IXUSR)
            self.assertEqual(codex_core.find_codex_bin("./bin/codex", base_dir=base_dir), str(rel_bin.resolve()))
            other_cwd = tmp / "other_cwd"
            (other_cwd / "bin").mkdir(parents=True)
            cwd_bin = other_cwd / "bin" / "codex"
            cwd_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            cwd_bin.chmod(cwd_bin.stat().st_mode | stat.S_IXUSR)
            empty_base = tmp / "empty_base"
            empty_base.mkdir()
            old_cwd = os.getcwd()
            try:
                os.chdir(other_cwd)
                with self.assertRaises(FileNotFoundError):
                    codex_core.find_codex_bin("./bin/codex", base_dir=empty_base)
            finally:
                os.chdir(old_cwd)

            # remove_cron_block returns False when # BEGIN marker is unclosed
            unclosed_dir = tmp / "unclosed_cb"
            unclosed_dir.mkdir()
            fake_cb, store_cb = make_fake_crontab(unclosed_dir, unclosed)
            self.assertFalse(codex_core.remove_cron_block("codex-warmup", crontab_bin=str(fake_cb)))
            self.assertEqual(store_cb.read_text(encoding="utf-8"), unclosed)


class ShellIntegrationTests(unittest.TestCase):
    def test_install_cron_and_warmup_sh_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_bin = tmp / "bin"
            fake_bin.mkdir()

            existing_cron = (
                "# BEGIN claude-warmup\n"
                "0 15 * * * /home/zihaod/Dev/agent-warmup/scripts/claude-warmup.sh\n"
                "# END claude-warmup\n"
                "# BEGIN codex-warmup\n"
                "0 15 * * * /old/warmup.sh\n"
                "1 20 * * * /old/warmup.sh\n"
                "2 1 * * * /old/warmup.sh\n"
                "3 6 * * * /old/warmup.sh\n"
                "# END codex-warmup\n"
            )
            fake_crontab, store = make_fake_crontab(tmp, existing_cron)

            counter_file = tmp / "calls.txt"
            fake_codex = fake_bin / "codex"
            fake_codex.write_text(
                f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

assert os.environ.get("TZ") == "America/Los_Angeles"
assert sys.stdin.read() == ""
p = Path({str(counter_file)!r})
n = int(p.read_text()) + 1 if p.exists() else 1
p.write_text(str(n))
if n == 1:
    print(json.dumps({{"type": "error", "message": "ERROR: You’ve hit your usage limit. Try again at Nov 15th, 2099 6:36 PM."}}))
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "ERROR: You’ve hit your usage limit. Try again at Nov 15th, 2099 6:36 PM."}}}}))
    sys.exit(1)
print(json.dumps({{"type": "item.completed", "item": {{"id": "1", "type": "agent_message", "text": "Hi!"}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 100, "output_tokens": 4}}}}))
""",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

            state_dir = tmp / "state"
            log_file = tmp / "warmup.log"
            env_file = tmp / ".env"
            env_file.write_text(
                f"""CODEX_MODEL="gpt-6-luna"
CODEX_PROMPT="hi"
CODEX_REASONING_EFFORT="low"
CODEX_WORKDIR="{tmp}"
CODEX_APPROVAL_POLICY="never"
CODEX_SANDBOX="read-only"
CODEX_EPHEMERAL="1"
CODEX_IGNORE_USER_CONFIG="1"
CODEX_IGNORE_RULES="1"
CODEX_SKIP_GIT_REPO_CHECK="1"
CODEX_LOG_FILE="{log_file}"
CODEX_STATE_DIR="{state_dir}"
CODEX_INTERVAL_SECONDS="18060"
CODEX_POST_RESET_DELAY_SECONDS="60"
CODEX_BUFFER_SECONDS="3"
CODEX_MAX_RETRIES="5"
CODEX_RETRY_DELAY_SECONDS="60"
CODEX_ATTEMPT_TIMEOUT_SECONDS="30"
CRON_BLOCK_NAME="codex-warmup"
CRON_TIMEZONE="America/Los_Angeles"
CRON_SCHEDULE="0 7 * * *
1 12 * * *"
""",
                encoding="utf-8",
            )

            sub_env = os.environ.copy()
            sub_env["PATH"] = f"{fake_bin}:{sub_env.get('PATH', '')}"
            sub_env["CODEX_WARMUP_ENV"] = str(env_file)
            sub_env["CRONTAB_BIN"] = str(fake_crontab)

            # 1. Install rolling cron: replaces 4 fixed slots with 1 rolling ticker, keeps claude-warmup
            res_install = subprocess.run(
                ["bash", str(INSTALL_SH)],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("NOTE: CRON_SCHEDULE is ignored", res_install.stderr)
            cron_text = store.read_text(encoding="utf-8")
            self.assertIn("# BEGIN claude-warmup", cron_text)
            self.assertNotIn("/old/warmup.sh", cron_text)
            self.assertIn(f"* * * * * PATH=", cron_text)
            self.assertIn("--cron", cron_text)

            # 2. Run warmup.sh --cron when immediate initial run hits future limit -> adjusts schedule
            res_tick1 = subprocess.run(
                ["bash", str(WARMUP_SH), "--cron"],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(res_tick1.stdout, "")  # cron mode stays quiet on stdout
            self.assertEqual(counter_file.read_text(encoding="utf-8"), "1")
            st1 = codex_core.read_json(state_dir / "state.json")
            self.assertEqual(st1["schedule_reason"], "limit_lifted_adjustment")
            self.assertIn("2099-11-15T18:37:03-08:00", st1["next_run_iso"])
            self.assertIn("SCHEDULE ADJUSTMENT:", log_file.read_text(encoding="utf-8"))

            # 3. Re-running install-cron.sh without --now/--at preserves the adjusted 2099 time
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

            # 5. Manual warmup.sh run succeeds and resets rolling interval to ~now + 18060s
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

            # 6. --set-next and install-cron.sh --at / --now work cleanly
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

            # 7. --remove removes only codex-warmup block
            subprocess.run(
                ["bash", str(INSTALL_SH), "--remove"],
                env=sub_env,
                capture_output=True,
                text=True,
                check=True,
            )
            final_cron = store.read_text(encoding="utf-8")
            self.assertIn("# BEGIN claude-warmup", final_cron)
            self.assertNotIn("codex-warmup", final_cron)

            # 8. --at + --now mutually exclusive rejected; --remove works without .env
            bad_flags = subprocess.run(
                ["bash", str(INSTALL_SH), "--at", "03:04", "--now"],
                env=sub_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(bad_flags.returncode, 2)

            no_env = sub_env.copy()
            no_env["CODEX_WARMUP_ENV"] = str(tmp / "missing.env")
            rm_no_env = subprocess.run(
                ["bash", str(INSTALL_SH), "--remove"],
                env=no_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("existed=False", rm_no_env.stdout)

    def test_relative_env_xdg_state_home_and_explicit_codex_bin(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            custom_codex_dir = tmp / "custom-codex"
            custom_codex_dir.mkdir()
            custom_codex = custom_codex_dir / "codex"
            custom_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            custom_codex.chmod(custom_codex.stat().st_mode | stat.S_IXUSR)

            fake_crontab, store = make_fake_crontab(tmp, "")
            xdg_dir = tmp / "xdg-state"
            rel_env_path = Path("sub") / ".env.rel"
            (tmp / "sub").mkdir()
            (tmp / rel_env_path).write_text(
                f"""CODEX_MODEL="gpt-6-luna"
CODEX_PROMPT="hi"
CODEX_REASONING_EFFORT="low"
CODEX_WORKDIR="{tmp}"
CODEX_APPROVAL_POLICY="never"
CODEX_SANDBOX="read-only"
CODEX_EPHEMERAL="1"
CODEX_IGNORE_USER_CONFIG="1"
CODEX_IGNORE_RULES="1"
CODEX_SKIP_GIT_REPO_CHECK="1"
CODEX_LOG_FILE="{tmp / 'warmup.log'}"
CODEX_BIN="{custom_codex}"
CODEX_MAX_RETRIES="5"
CODEX_RETRY_DELAY_SECONDS="60"
CODEX_ATTEMPT_TIMEOUT_SECONDS="30"
CRON_BLOCK_NAME="codex-warmup-rel"
CRON_TIMEZONE="America/Los_Angeles"
""",
                encoding="utf-8",
            )

            sub_env = os.environ.copy()
            sub_env["CODEX_WARMUP_ENV"] = str(rel_env_path)
            sub_env["XDG_STATE_HOME"] = str(xdg_dir)
            sub_env["CRONTAB_BIN"] = str(fake_crontab)
            sub_env.pop("CODEX_STATE_DIR", None)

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
            resolved_state = str((xdg_dir / "agent-warmup" / "codex-warmup-rel").resolve())
            self.assertIn(f"CODEX_WARMUP_ENV={resolved_env}", cron_line)
            self.assertIn(f"CODEX_STATE_DIR={resolved_state}", cron_line)
            self.assertIn(str(custom_codex_dir), cron_line)


if __name__ == "__main__":
    unittest.main(verbosity=2)
