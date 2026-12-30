# agent-warmup

Schedule tiny Codex CLI and/or Claude Code CLI prompts from a trusted machine that is already logged in to your personal subscription accounts. Its only job is to send one small message at a time you choose, so your rolling usage windows (5‑hour and/or weekly) re-anchor on a predictable schedule instead of drifting.

## Why you'd want this

Subscription limits (ChatGPT/Codex Plus/Pro and Claude Pro/Max) reset on a **rolling** basis, not on a fixed calendar clock. Rolling windows (e.g., 5‑hour or 7‑day timers) **start on your first message** and restore your quota when the timer expires. Crucially, the timer for the *next* window does not begin until you send a message after the current one expires.

So the reset time is wherever your first-message-after-reset happens to land. Skip a beat and it slides later every day or week.

### A simple example

Say your current weekly window started **Tuesday 04:05** and therefore resets the following **Tuesday 04:05**.

- **You send a message right at reset (Tue 04:05).** The new 7‑day window anchors there, and your next reset stays pinned to Tuesday 04:05 — an off-hours time you'll never notice.
- **You're busy and don't touch Codex until Friday 14:00.** The new window only starts then, so your reset has now *rolled* to Friday 14:00 — the middle of a workday. Do this a few weeks running and your reset keeps sliding, until you're hitting the wall mid-afternoon and waiting for a window that no longer opens while you sleep.

This tool fires a one-word prompt (`hi`) via cron at your chosen time, so the window re-anchors at the same off-hours slot every cycle.

### What this does and does not do

- It **does** control *when* your rolling window anchors, keeping your reset predictable and off-hours.
- It **does not** grant extra usage, raise limits, or turn a rolling quota into a fixed-calendar reset. You get the same quota either way — only the timing of the anchor changes.

## Quick Start

On the trusted machine where Codex and/or Claude Code is logged in:

```bash
INSTALL_DIR="$HOME/Dev/agent-warmup"   # change this to any directory you want
mkdir -p "$(dirname "$INSTALL_DIR")"
git clone <your-repo-url> "$INSTALL_DIR"
cd "$INSTALL_DIR"
cp scripts/.env.example scripts/.env               # for Codex
cp scripts/.env.claude.example scripts/.env.claude # for Claude
```

The repo can live anywhere. The scripts resolve paths from their own location, and `scripts/install-cron.sh` / `scripts/install-claude-cron.sh` install cron for the clone you run them from.

Edit `scripts/.env` or `scripts/.env.claude` if you want a different schedule or model:

```bash
nano scripts/.env
nano scripts/.env.claude
```

Test one warmup run:

```bash
# Codex
./scripts/warmup.sh
tail -100 scripts/warmup.log

# Claude
./scripts/claude-warmup.sh
tail -100 scripts/claude-warmup.log
```

Install or update the cron schedules:

```bash
# Codex (rolling 5h schedule via 1-minute ticker; optionally pass --at HH:MM or --now)
./scripts/install-cron.sh

# Claude (rolling 5h schedule via 1-minute ticker; optionally pass --at HH:MM or --now)
./scripts/install-claude-cron.sh
```

Both **Codex** (`CODEX_INTERVAL_SECONDS=18060`) and **Claude** (`CLAUDE_INTERVAL_SECONDS=18060`) use a **rolling 5-hour schedule** (5h 1m) driven by a 1-minute cron ticker (`* * * * * ... --cron`) and persistent state in `~/.local/state/agent-warmup/<CRON_BLOCK_NAME>/state.json`. Whenever a run hits a usage limit, it automatically adjusts the rolling schedule to the limit-lifted timestamp instead of waiting for fixed slots.

## How Rolling Scheduling Works

Instead of firing at 4 fixed daily clock times, `scripts/warmup.sh` / `scripts/codex-warmup.py` (Codex) and `scripts/claude-warmup.sh` / `scripts/claude-warmup.py` (Claude) track `next_run_epoch` in state and re-schedule dynamically after each attempt:

1. **Normal 5-hour rolling cadence (`rolling_5h`):**
   - After a warmup succeeds, the next run is scheduled for `completion_time + INTERVAL_SECONDS` (default `18060s` = `5h 1m`). The extra 60s margin avoids firing inside the tail end of the expiring 5-hour window.
   - `TZ=CRON_TIMEZONE` is passed to `codex exec` / `claude -p` so any rate-limit reset clock times are formatted in the same timezone used by the parser.

2. **Automatic adjustment when usage limit is reached (`limit_lifted_adjustment`):**
   - When Codex or Claude reports a usage limit (e.g., `try again at 8:53 PM.`, `resets 3:50pm (UTC)`, `resets Nov 15th, 2026 6:36 PM.`, or `resets in 4 hours and 12 minutes`), the runner parses the reset timestamp.
   - If the reset time is in the future, it adjusts `next_run_epoch` to:
     - `limit_lifted + POST_RESET_DELAY_SECONDS + BUFFER_SECONDS` (default `+60s + 3s = +63s`) for clock/date reset messages (protecting against minute-rounding skew), or
     - `limit_lifted + BUFFER_SECONDS` (default `+3s`) for explicit relative durations (`try again in ...` / `resets in ...`).
   - It writes an explicit `SCHEDULE ADJUSTMENT` entry to `scripts/warmup.log` / `scripts/claude-warmup.log` recording the previous scheduled time, previous reason, parsed reset timestamp, offset, wait duration, and adjusted next run time:

     ```text
     [2026-12-13T17:02:15-08:00] Usage limit reached (current-window): ERROR: You’ve hit your usage limit. ... try again at 8:53 PM.
     [2026-12-13T17:02:15-08:00] SCHEDULE ADJUSTMENT: adjusted 5h interval from 2026-12-13T17:02:00-08:00 (2026-12-14T01:02:00Z) (reason=rolling_5h) to limit-lifted time 2026-12-13T20:54:03-08:00 (2026-12-14T04:54:03Z) (limit_lifted=2026-12-13T20:53:00-08:00 (2026-12-14T04:53:00Z), offset=+63s, wait=3h51m48s, parsed='8:53 PM'); 5h cadence will re-anchor after reset run succeeds
     ```

   - Once the adjusted run executes and succeeds, the 5-hour rolling interval re-anchors from that completion time (`+INTERVAL_SECONDS`).

3. **Reset-boundary, unparseable limit, and error fallbacks:**
   - **Boundary skew (`boundary_retry`):** If a parsed reset time is `<= now` (e.g., clock skew or minute rounding right at reset), it retries progressively (`10s`, `20s`, `30s`, `60s`, then `120s..600s`; sleeping inline up to `75s` so boundary glitches settle in one tick).
   - **Unparseable rate limits (`rate_limit_backoff`):** If a rate-limit message omits a timestamp (e.g., `Try again later.`), it backs off progressively (`RETRY_DELAY_SECONDS`, `120s`, `300s`, `600s`, `1800s`, capped at `INTERVAL_SECONDS`) and logs `SCHEDULE ADJUSTMENT`.
   - **Transient/auth/fatal errors:** Retries up to `MAX_RETRIES` (default `5`) / `3` auth retries, then cools down to `now + INTERVAL_SECONDS` instead of deleting or stalling the rolling schedule.
   - **Concurrency & host sleep:** Protected by `flock` (`run.lock`). If the host sleeps or reboots past `next_run_epoch`, the next cron minute tick runs immediately and re-anchors.

## Configuration

All local settings live in `scripts/.env` (Codex) and `scripts/.env.claude` (Claude), which are ignored by git. Start from:

```bash
cp scripts/.env.example scripts/.env
cp scripts/.env.claude.example scripts/.env.claude
```

Default Codex values (`scripts/.env.example`):

```bash
CODEX_MODEL="gpt-6-luna"
CODEX_PROMPT="hi"
CODEX_REASONING_EFFORT="low"
CODEX_WORKDIR=".."
CODEX_APPROVAL_POLICY="never"
CODEX_SANDBOX="read-only"
CODEX_EPHEMERAL="1"
CODEX_IGNORE_USER_CONFIG="1"
CODEX_IGNORE_RULES="1"
CODEX_SKIP_GIT_REPO_CHECK="1"
CODEX_LOG_FILE="warmup.log"
CODEX_INTERVAL_SECONDS="18060"
CODEX_POST_RESET_DELAY_SECONDS="60"
CODEX_BUFFER_SECONDS="3"
CODEX_MAX_RETRIES="5"
CODEX_RETRY_DELAY_SECONDS="60"
CODEX_ATTEMPT_TIMEOUT_SECONDS="300"
CRON_BLOCK_NAME="codex-warmup"
CRON_TIMEZONE="America/Los_Angeles"
# Optional first-run clock time on initial install (empty = run on next cron tick):
# CODEX_INITIAL_TIME="07:00"
```

Default Claude values (`scripts/.env.claude.example`):

```bash
CLAUDE_MODEL="haiku"
CLAUDE_PROMPT="hi"
CLAUDE_EFFORT="low"
CLAUDE_WORKDIR=".."
CLAUDE_PERMISSION_MODE="dontAsk"
CLAUDE_DISABLE_TOOLS="1"
CLAUDE_EPHEMERAL="1"
CLAUDE_SAFE_MODE="1"
CLAUDE_DISABLE_SLASH_COMMANDS="1"
CLAUDE_LOG_FILE="claude-warmup.log"
CLAUDE_INTERVAL_SECONDS="18060"
CLAUDE_POST_RESET_DELAY_SECONDS="60"
CLAUDE_BUFFER_SECONDS="3"
CLAUDE_MAX_RETRIES="5"
CLAUDE_RETRY_DELAY_SECONDS="60"
CLAUDE_ATTEMPT_TIMEOUT_SECONDS="180"
CRON_BLOCK_NAME="claude-warmup"
CRON_TIMEZONE="America/Los_Angeles"
# Optional first-run clock time on initial install (empty = run on next cron tick):
# CLAUDE_INITIAL_TIME="07:00"
```

### Timezone handling

Set `CRON_TIMEZONE` to your local IANA timezone (e.g. `America/New_York`, `Europe/London`, `Asia/Tokyo`). Both `codex-warmup.py` and `claude-warmup.py` use Python's `zoneinfo` natively on both macOS and Linux (DST-aware; no GNU `date` required). If `CRON_TIMEZONE` is unset, they detect the host's IANA timezone automatically.

The prompt is kept to a single word and the run is locked down (`read-only` sandbox / disabled tools, ephemeral session) so the warmup touches nothing and spends as little quota as possible.

Path behavior:

- `CODEX_WORKDIR=".."` / `CLAUDE_WORKDIR=".."` means the repo root, because it is resolved relative to `scripts/`.
- `CODEX_LOG_FILE="warmup.log"` / `CLAUDE_LOG_FILE="claude-warmup.log"` writes to `scripts/` (rotated to `.1` above 1 MiB).
- `CODEX_STATE_DIR` / `CLAUDE_STATE_DIR` overrides the rolling state directory (default: `~/.local/state/agent-warmup/<CRON_BLOCK_NAME>`).
- Absolute paths also work for workdir, log file, and state directory.

## Check Status & Manage Schedule

Check login status:

```bash
codex login status
claude auth status
```

Inspect rolling schedule state, next run time, and last limit adjustment:

```bash
./scripts/warmup.sh --status
./scripts/claude-warmup.sh --status
```

Check the installed cron job:

```bash
crontab -l
```

Check whether cron is running:

```bash
systemctl is-active cron || systemctl is-active crond
```

Check warmup logs (including `SCHEDULE ADJUSTMENT` entries):

```bash
tail -100 scripts/warmup.log
tail -100 scripts/claude-warmup.log
grep "SCHEDULE ADJUSTMENT" scripts/warmup.log scripts/claude-warmup.log
```

Run manually immediately (also updates the rolling schedule):

```bash
./scripts/warmup.sh
./scripts/claude-warmup.sh
```

Override or re-initialize the next scheduled run time manually (in `CRON_TIMEZONE`):

```bash
./scripts/warmup.sh --set-next 03:04
./scripts/install-cron.sh --at 2026-12-14T03:04:17
./scripts/install-cron.sh --now

./scripts/claude-warmup.sh --set-next 03:04
./scripts/install-claude-cron.sh --at 2026-12-14T03:04:17
./scripts/install-claude-cron.sh --now
```

Remove the scheduled job:

```bash
./scripts/install-cron.sh --remove
./scripts/install-claude-cron.sh --remove
```

## Why Not GitHub Actions

GitHub Actions is the wrong transport for a **personal** ChatGPT/Codex subscription. It is not that Codex can't run in CI — it's that there is no supported, durable way to run it there *on your subscription quota*. Every path either bills the wrong account or breaks on its own.

- **No headless token flow.** Codex can run non-interactively, but a personal account has no supported long-lived token for automation — there is no equivalent of Claude's `claude setup-token`. `codex login` runs a browser OAuth flow and stores short-lived credentials locally; it does not mint a CI credential.
- **Managed/API tokens bill the wrong account.** An OpenAI API key works fine in Actions, but it draws on OpenAI Platform pay-as-you-go billing, not your ChatGPT/Codex subscription — so it defeats the entire point of a subscription warmup. Workspace-admin-issued tokens are an org (Business/Enterprise) feature, not something a personal account can create.
- **Copying `~/.codex/auth.json` into Secrets breaks itself.** It may work for a run or two, then stop. The stored access token is short-lived, and OpenAI rotates the refresh token every time Codex refreshes. On your own machine Codex writes the new token back; in a CI runner the filesystem is ephemeral, so the rotated token is discarded and the next run presents an already-invalidated one. You'd also be putting a broad-scope credential for your whole ChatGPT account into CI, exposed to any workflow or PR that can read secrets — unsupported and needlessly risky.
- **Scheduled workflows are unreliable anyway.** GitHub throttles `schedule:` triggers under load and auto-disables scheduled workflows after ~60 days of repo inactivity — the opposite of what you want for a set-and-forget weekly warmup.

For a personal subscription, use cron or a systemd timer on a trusted machine where Codex is already logged in.

## Files

```text
scripts/codex_core.py           Shared Codex CLI runner, reset parser, state I/O, and cron helpers.
scripts/rolling_core.py         Shared rolling 5h scheduler engine for Codex and Claude.
scripts/codex-warmup.py         Rolling 5h Codex warmup scheduler and limit-lifted adjuster.
scripts/warmup.sh               Shell entrypoint for rolling Codex warmup (--cron, --status, --init, --set-next).
scripts/install-cron.sh         Installs an idempotent rolling Codex cron ticker block.
scripts/test_codex_warmup.py    Unit and shell integration tests for the rolling Codex warmup.
scripts/codex-once.py           One-time Codex warmup runner with reset-time awareness.
scripts/test_codex_once.py      Unit and integration tests for codex-once.py.
scripts/.env.example            Sample local Codex config.
scripts/.env                    Local Codex config, ignored by git.
scripts/warmup.log              Local Codex log, ignored by git.
scripts/claude_core.py          Shared Claude CLI runner, outcome classifier, and helpers.
scripts/claude-warmup.py        Rolling 5h Claude warmup scheduler and limit-lifted adjuster.
scripts/claude-warmup.sh        Shell entrypoint for rolling Claude warmup (--cron, --status, --init, --set-next).
scripts/install-claude-cron.sh  Installs an idempotent rolling Claude cron ticker block.
scripts/test_claude_warmup.py   Unit and shell integration tests for the rolling Claude warmup.
scripts/claude-once.py          One-time Claude warmup runner with reset-time awareness.
scripts/test_claude_once.py     Unit and integration tests for claude-once.py.
scripts/.env.claude.example     Sample local Claude config.
scripts/.env.claude             Local Claude config, ignored by git.
scripts/claude-warmup.log       Local Claude log, ignored by git.
```

## License

AGPL-3.0
