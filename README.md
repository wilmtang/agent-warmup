# codex-warmup

Schedule a tiny Codex CLI prompt from a trusted machine that is already logged in to a personal ChatGPT/Codex account. Its only job is to send one small message at a time you choose, so your weekly usage window re-anchors on a predictable schedule instead of drifting.

## Why you'd want this

Codex subscription limits (Plus/Pro) reset on a **rolling** basis, not on a fixed calendar clock. The weekly window is a 7‑day timer that **starts on your first message** and restores your quota 7 days later. Crucially, the timer for the *next* window does not begin until you send a message after the current one expires.

So the reset time is wherever your first-message-after-reset happens to land. Skip a beat and it slides later every week.

### A simple example

Say your current weekly window started **Tuesday 04:05** and therefore resets the following **Tuesday 04:05**.

- **You send a message right at reset (Tue 04:05).** The new 7‑day window anchors there, and your next reset stays pinned to Tuesday 04:05 — an off-hours time you'll never notice.
- **You're busy and don't touch Codex until Friday 14:00.** The new window only starts then, so your reset has now *rolled* to Friday 14:00 — the middle of a workday. Do this a few weeks running and your reset keeps sliding, until you're hitting the wall mid-afternoon and waiting for a window that no longer opens while you sleep.

This tool fires a one-word prompt (`hi`) via cron at your chosen time, so the window re-anchors at the same off-hours slot every week.

### What this does and does not do

- It **does** control *when* your rolling window anchors, keeping your reset predictable and off-hours.
- It **does not** grant extra usage, raise limits, or turn a rolling quota into a fixed-calendar reset. You get the same quota either way — only the timing of the anchor changes.

## Quick Start

On the trusted machine where Codex is logged in:

```bash
INSTALL_DIR="$HOME/Dev/codex-warmup"   # change this to any directory you want
mkdir -p "$(dirname "$INSTALL_DIR")"
git clone <your-repo-url> "$INSTALL_DIR"
cd "$INSTALL_DIR"
cp scripts/.env.example scripts/.env
```

The repo can live anywhere. The scripts resolve paths from their own location, and `scripts/install-cron.sh` installs cron for the clone you run it from.

Edit `scripts/.env` if you want a different schedule or model:

```bash
nano scripts/.env
```

Test one warmup run:

```bash
./scripts/warmup.sh
tail -100 scripts/warmup.log
```

Install or update the cron schedule:

```bash
./scripts/install-cron.sh
```

The default schedule is:

```cron
5 4 * * 2
```

That means every Tuesday at `04:05` in your `CRON_TIMEZONE`. The install script automatically converts it to the host machine's system timezone, so you never need to do the math yourself.

## Configuration

All local settings live in `scripts/.env`, which is ignored by git. Start from:

```bash
cp scripts/.env.example scripts/.env
```

Default values:

```bash
CODEX_MODEL="gpt-5.4-mini"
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
CODEX_MAX_RETRIES="5"
CODEX_RETRY_DELAY_SECONDS="60"
CODEX_ATTEMPT_TIMEOUT_SECONDS="180"
CRON_BLOCK_NAME="codex-warmup"
CRON_TIMEZONE="America/Los_Angeles"
CRON_SCHEDULE="5 4 * * 2"
```

### Timezone handling

Set `CRON_TIMEZONE` to your local IANA timezone (e.g. `America/New_York`, `Europe/London`, `Asia/Tokyo`). Write your `CRON_SCHEDULE` entries in that timezone — `install-cron.sh` detects the host's system timezone and converts automatically.

If `CRON_TIMEZONE` is not set, schedules are assumed to already be in the host's timezone (the original behavior).

> **Note:** The conversion uses a static offset and does not track DST transitions. Schedules may shift by one hour across DST boundaries — negligible for a warmup script.

### Multiple schedules

`CRON_SCHEDULE` supports multiple newline-separated cron expressions. Each line becomes its own cron entry:

```bash
CRON_SCHEDULE="5 4 * * 2
0 7 * * *
1 12 * * *"
```

The prompt is kept to a single word and the run is locked down (`read-only` sandbox, `never` approvals, ephemeral session) so the warmup touches nothing and spends as little quota as possible.

Path behavior:

- `CODEX_WORKDIR=".."` means the repo root, because it is resolved relative to `scripts/`.
- `CODEX_LOG_FILE="warmup.log"` writes to `scripts/warmup.log`.
- Absolute paths also work for `CODEX_WORKDIR` and `CODEX_LOG_FILE`.

Retry behavior with the defaults:

- 1 initial attempt plus 5 retries.
- 60 seconds between attempts.
- 180-second timeout per attempt.
- Logs are written to `scripts/warmup.log`, which is ignored by git.

## Check Status

Check that Codex is logged in:

```bash
codex login status
```

Check the installed cron job:

```bash
crontab -l
```

Check whether cron is running:

```bash
systemctl is-active cron || systemctl is-active crond
```

Check warmup logs:

```bash
tail -100 scripts/warmup.log
```

Run manually:

```bash
./scripts/warmup.sh
```

Remove the scheduled job:

```bash
CRON_BLOCK_NAME="codex-warmup"   # match scripts/.env if you changed it
crontab -l | sed "/# BEGIN ${CRON_BLOCK_NAME}/,/# END ${CRON_BLOCK_NAME}/d" | crontab -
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
scripts/warmup.sh        Runs the warmup with retries and logging.
scripts/install-cron.sh  Installs an idempotent cron block.
scripts/.env.example     Sample local config.
scripts/.env             Local config, ignored by git.
scripts/warmup.log       Local log, ignored by git.
```

## License

AGPL-3.0
