# codex-warmup

Schedule a tiny Codex CLI prompt from a trusted machine that is already logged in to a personal ChatGPT/Codex account.

This does not create more usage, bypass limits, or convert a rolling quota into a fixed reset. It only starts a small Codex run at the time you choose.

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

That means every Tuesday at `04:05` in the machine's local timezone. On a UTC server, that is Tuesday `04:05 UTC`.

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
CRON_SCHEDULE="5 4 * * 2"
```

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

## Why No GitHub Actions

GitHub Actions is the wrong transport for a personal ChatGPT/Codex subscription.

Codex can run non-interactively, but a personal account does not expose a supported long-lived OAuth token flow like `claude setup-token`. The documented `CODEX_ACCESS_TOKEN` path is for Codex access tokens created from ChatGPT workspace admin settings, which are documented for Business and Enterprise workspaces.

An OpenAI API key would work in GitHub Actions, but that uses OpenAI Platform billing, not a personal ChatGPT/Codex subscription quota. Copying `~/.codex/auth.json` into GitHub Secrets might appear to work for a while, but it is unsupported and turns a local browser session into a CI credential leak.

For a personal subscription, use cron or systemd timers on a trusted machine where Codex is already logged in.

## Files

```text
scripts/warmup.sh        Runs the warmup with retries and logging.
scripts/install-cron.sh  Installs an idempotent cron block.
scripts/.env.example     Sample local config.
scripts/.env             Local config, ignored by git.
scripts/warmup.log       Local log, ignored by git.
```

## License

MIT
