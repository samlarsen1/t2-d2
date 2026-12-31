# T2-D2 — Robotic Trading Engine for Trading212 ISAs

<p align="center"><img src="docs/images/t2-d2.jpg" width="320" alt="t2-d2: a robot cube; its screen shows a rising arrow and the word BID"></p>

> "Beep boop. Buy the dip." — T2-D2

A fully automated, schedule-driven DCA (Dollar Cost Averaging) trading bot for Trading212 ISAs, run locally from the command line. Monitors configured stock tickers across UK, US, and European markets — identifying downtrends and incrementally increasing positions within configurable risk thresholds.

## Part of the T2 system

This repo is one of the T2 droids, coordinated from the `t2-hq` repo, which holds the system
architecture (`ARCHITECTURE.md`) and plan (`PLAN.md`). All the T2 repos live under the same
GitHub owner as this one.

| Repo | Role |
|---|---|
| **t2-d2** (this repo) | buys dips; places buy orders on its own timers |
| `t2-k2` | harvests gains from overbought holdings; places sell orders |
| `t2-bb8` | harvests the Trading212 instrument list; metadata only |
| `t2-3po` | advisory council; reviews theses, strategy and configuration; read-only |
| `t2-hq` | hub: plan, architecture, and the orchestrator and Telegram interface |

T2-D2 is the buy side of the execution layer. It trades by the rules in your private configuration (see [Configuration](#configuration)), with no LLM and no approval step in the order path. `t2-3po` reads them to suggest changes; a suggestion only takes effect as a reviewed change to those files. It runs on its own and doesn't need the other repos to be running.

---

## Architecture

```
t2-d2/
├── examples/                # made-up configuration, copied from t2-hq; never places an order
├── deploy/systemd/          # unit template + render.py, used by t2-hq's bin/t2-deploy
├── packages/
│   ├── t2d2-client/         # Trading212 REST API client
│   ├── t2d2-market-data/    # Market data providers + trend analysis
│   └── t2d2-algo/           # Algorithm engine (mild → aggressive strategies)
└── services/
    └── scheduler/           # `t2d2` CLI entrypoint; t2contract.py is vendored from t2-hq
```

---

## Trading Logic

Each run:
1. Fetches available ISA cash balance from Trading212
2. Pulls OHLCV data for configured tickers (about 220 trading days, or a year for `deep_value`)
3. Analyses trend direction and magnitude per ticker
4. Applies each ticker's configured strategy (deep_value / mild / moderate / aggressive) to determine if/how much to buy
5. Executes limit or market orders via Trading212 API
6. Logs each executed trade and a session summary, with a Trading212 instrument page link per trade (the pattern is only confirmed for US shares; UK/EU links are best guesses)

### Strategy Modes

Each stock names one mode, and each mode's figures are the operator's own (see
[Configuration](#configuration)):

| Mode | Buys on | Typical use |
|---|---|---|
| `deep_value` | a long-term downtrend, looked at once a week | major, sustained falls |
| `mild` | a clear fall over both a day and a month | small, cautious buys |
| `moderate` | a smaller daily fall | balanced |
| `aggressive` | a small daily fall | more buys, and larger ones |

`deep_value` ignores daily dips (its `trigger` is `long_term_downtrend`). It buys only when a stock is
close to its 52-week closing low (`max_pct_above_52w_low`), or has fallen far enough over the last
quarter or half year (`min_quarter_change_pct`, `min_half_year_change_pct`) and is still below its
50-day SMA. The RSI gate and the other risk limits still apply. `trade_weekday` and `trade_sessions`
limit it to one weekly session; if one of that session's markets is closed that day, the week is
skipped. These tickers fetch a year of prices, and a ticker listed for less than a year never counts as
being at its 52-week low. When `max_trades_per_run` caps the buys, `deep_value` buys are ranked by their
quarter or half-year fall (whichever is deeper), so a long slide isn't pushed out because the stock
happens to be up that day.

**Rising long-term SMA (all modes except `deep_value`).** No buy is placed unless a long simple
moving average of closes, 200 days by default, is strictly higher today than it was 20 trading days ago. It is checked after the dip or
downtrend trigger and before the RSI gate, and the skip reason reads `SMA200 not rising: …`. A ticker
with fewer than 220 closes never passes (`SMA200 slope unknown: …`), so recent listings are not
bought. Both periods are set by `trend_sma_days` / `trend_slope_days` under `analysis` in
`strategy.yaml`; a mode opts out with `require_rising_trend_sma: false`. `deep_value` does, because
the long slides it buys almost always have a falling 200-day SMA. Modes with the gate fetch at least
~220 trading days of prices, served mostly from the [price cache](#price-cache).

---

## Schedules

Sessions are defined in `schedules.yaml`: a name, a time in the market's own time zone (so it follows
daylight-saving changes), the markets it covers, and an `action`:

| `action` | What the session does |
|---|---|
| `trade` | decides, and places orders unless it is a dry run |
| `analyse` | decides, and never places or cancels an order |
| `report` | sends a portfolio summary only |

---

## Quick Start

### Prerequisites
- Python 3.12+
- [uv](https://github.com/astral-sh/uv) package manager
- Trading212 API key (live or demo)

### Local Setup

```bash
# Install Python workspace
uv sync --all-packages

# Copy and fill in secrets
cp .env.example .env

# Run a single trading cycle locally (dry-run)
uv run t2d2 --session eu_morning --dry-run

# Place real orders for this run only (overrides DRY_RUN=true in .env)
uv run t2d2 --session eu_morning --no-dry-run

# Show the enabled sessions and their times, and run nothing
uv run t2d2 --show-schedule
```

Session names come from your `schedules.yaml`. On the examples they are `uk_midday`, `us_midday` and
`weekly_check`.

`--dry-run` / `--no-dry-run` override `DRY_RUN` for a single run; with neither flag, `DRY_RUN`
decides (default `true`).

### Run reports, exit codes and locks

T2-D2 follows the T2 droid contract (t2-hq `CONTRACT.md`):

- **Run report.** Every run writes a JSON report to `var/runs/<UTC timestamp>-<command>.json`
  (or `$T2_RUNS_DIR`). It records the version, command, start and end time, dry-run flag, status,
  exit code, a one-line summary and errors. Its `result` holds the session, the cash available, every decision with its reason, the stocks left out because no usable prices came back after a second try (`unpriced`, also sent to Telegram; the run still counts as `ok`), and the trades placed or simulated; each order attempt carries Trading212's `order_id` (`null` in a dry run), so the trade ledger (t2-r2) can match it to Trading212's order history. It also carries `client_ref`, a uuid for the attempt that appears in every log line about it (Trading212 takes no client reference, so it stays local), `placed_at`, and `placement`: `placed`, `recovered`, `unknown`, `failed` or `dry_run`. Order placement is never retried after a timeout or dropped connection, because Trading212's order endpoints aren't idempotent and a resend could buy twice. Instead t2-d2 looks for the order among open orders and the ticker's recent history; if it finds it the id is recorded as `recovered`, and if not the placement is `unknown` and the run fails so you can check Trading212. The same happens when an order is accepted but the answer can't be read. An order that Trading212 refuses, or that can't be sent, is `failed`: it is listed in the report's errors and in the session's Telegram message, and the run fails. The one refusal that is tried again, once, is a quantity with too many decimals: it is rounded down to what the instrument accepts, if the trade is still worth at least its strategy's `min_trade_gbp`. A session with errors is `failed`; a crash is recorded as `failed` before its traceback goes to the log. `--report PATH` writes it somewhere else.
- **Exit codes:** `0` success, `1` the run failed, `2` configuration or usage error, `3` skipped
  (a blackout date, a disabled session, or a lock is held).
- **One run at a time.** A second run while one is in progress exits `3` at once.
- **The Trading212 account is shared.** Before calling Trading212 a run waits for the account lock,
  which every droid takes, so droids on independent timers don't trip the per-account rate limits.
  If it is still held after 10 minutes (`T2_T212_LOCK_TIMEOUT`, in seconds), the run exits `3`.

Locks live in `/run/user/<uid>/t2` (or `$T2_LOCK_DIR`).

```bash
uv run t2d2 --session eu_morning --dry-run
ls var/runs/
```

### Development

```bash
# Install and enable pre-commit hooks (run once after cloning)
uv sync
pre-commit install

# Hooks run automatically on commit: detect-secrets, ruff, bandit, semgrep, pip-audit, mypy, pytest,
# plus a branch name check (see Branch naming below)
# To run manually against all files:
pre-commit run --all-files
```

#### Branch naming

Commit on a branch named after the type of change, in lowercase with hyphens:

| Pattern | Use for |
|---------|---------|
| `feature/<name>` | New behaviour |
| `bug/<name>` | Fixes |
| `task/<name>` | Everything else: config, docs, dependencies, CI |
| `hotfix/<name>` | Urgent fixes |
| `dependabot/...` | Created by Dependabot, so `<name>` doesn't need to be lowercase-with-hyphens |

```bash
git switch -c feature/min-trade-floor
```

The `branch-name` hook rejects commits on any other branch, including `main`. If you installed the
hooks before this check was added, run `pre-commit install` again to enable it.

GitHub enforces the same convention with these rulesets:

| Ruleset | Applies to | Rules |
|---------|------------|-------|
| `main` | `main` | Requires a pull request and the `Branch name` check, so only branches following the patterns above can merge. Also requires CodeQL results, blocks deletion and force-pushes, and requests a Copilot review |
| `branches` | `feature/**`, `bug/**`, `task/**`, `hotfix/**` | Blocks force-pushes; deletion is allowed. `dependabot/**` is left out because Dependabot force-pushes when it rebases its branches |
| `branch-naming` | Everything else | Blocks creating the branch |

Branches are deleted from GitHub automatically after merging. `branch-naming` only checks the
prefix, so a name like `task/Bad_Name` can be pushed, but the `Branch name` check stops it merging.
It also excludes `dependabot/**/*` as well as `dependabot/**`, because a trailing `**` doesn't match
further slashes and Dependabot's names have them (`dependabot/pip/foo-1.2.3`).

```bash
# Show which rules apply to a branch name
gh api repos/<owner>/t2-d2/rules/branches/task/my-change --jq '.[].type'
```

#### Vulnerability scanning

These hooks block the commit on any finding:

| Hook | Checks | Runs when |
|------|--------|-----------|
| `bandit` | Insecure Python patterns, medium severity and above (config in `pyproject.toml`) | Python files change |
| `semgrep` | Semgrep's OWASP Top 10 and Python rulesets, fetched from its registry (needs network) | Any file changes |
| `pip-audit` | Every package in `uv.lock` against known advisories (needs network) | Every commit |

```bash
# Run one scanner on its own
pre-commit run bandit --all-files
pre-commit run semgrep --all-files
pre-commit run pip-audit --all-files

# Fix a vulnerable dependency, then re-run pip-audit
uv lock --upgrade-package <package>
uv sync
```

`pip-audit` runs on every commit, so a newly published advisory blocks all commits until the package
is upgraded. The [Dependency Audit](.github/workflows/dependency-audit.yml) workflow also runs it
daily on GitHub Actions to catch advisories on days with no commits. To trigger it manually:

```bash
gh workflow run dependency-audit.yml
```

`uv` also ignores package versions published in the last 7 days
(`exclude-newer` in `pyproject.toml`), so a very recent fix may need a short wait. If the fix is too
new, or you're offline, commit with `SKIP=pip-audit git commit` and upgrade once you can. Semgrep
blocks any shorter cooldown (`uv-missing-dependency-cooldown`).

Dependabot checks weekly for newer GitHub Actions versions and opens a pull request for each one
(config in `.github/dependabot.yml`). It keeps them pinned to commit SHAs and skips versions published
in the last 7 days. It doesn't cover Python packages: upgrade those with `uv lock` and rely on
`pip-audit` to flag vulnerable ones.

### Running on a Schedule

Two ways, never both on the same machine (each would place the session's orders):

- **With the T2 system:** deploy with t2-hq's `bin/t2-deploy`, which installs systemd *user* units.
  See [Deployment](#deployment).
- **Standalone, for example on a Raspberry Pi:** follow [install.md](install.md), which installs
  system units by hand.

---

## Telegram Notifications

Optional: get a Telegram message for every executed (or simulated) trade, with a link to the instrument. A session that places no trades sends a single "no trades today" message instead, a session that cancels expired limit orders lists them in a separate message, and `daily_close_wrap` sends a portfolio summary (cash, invested value, positions, orders filled today).

1. In Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token it gives you.
2. Open your new bot and send it any message (bots can only message chats that have messaged them first).
3. Find your chat ID:

   ```bash
   curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates" | grep -o '"chat":{"id":[0-9-]*'
   ```

4. Add both to `.env`:

   ```bash
   TELEGRAM_BOT_TOKEN=<TOKEN>
   TELEGRAM_CHAT_ID=<CHAT_ID>
   ```

5. Send a test message:

   ```bash
   set -a; . ./.env; set +a
   curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/sendMessage" -d chat_id="$TELEGRAM_CHAT_ID" -d text="T2-D2 test"
   ```

A failed message is logged as `telegram_send_failed` and never stops the run. Leave either variable unset to turn notifications off.

---

## Configuration

The stocks, schedules and rules are your own, and live in a private folder that all the T2 apps share.
The [guide in t2-hq](https://github.com/samlarsen1/t2-hq/blob/main/examples/README.md) explains how to set
one up. T2-D2 uses the first of these:

1. `T2_CONFIG_DIR`, such as `../t2-config`, starting at this app's own folder: `stocks.yaml`,
   `schedules.yaml`, and the `buy` section of `strategy.yaml`. If anything is missing or invalid, the run
   stops with exit code 2.
2. A `config/` folder of your own in this checkout, if there is one. Git ignores it.
3. The made-up files in [`examples/`](examples). **Real orders are refused on these**, and on a
   configuration whose stocks or rules are still the example's.

Each run report records the configuration's folder and Git commit under `result.config`.

- `stocks.yaml` — ticker lists by market; every ticker must set `strategy` (`deep_value` / `mild` / `moderate` / `aggressive`)
- `strategy.yaml` — mode definitions and global risk limits, including `min_trade_floor_gbp`, which raises any smaller percentage-based trade to that amount without touching `min_cash_reserve_gbp` or taking a stock past its mode's `max_portfolio_weight_pct`, and `limit_order_expiry_days`, the age at which the bot cancels its own unfilled limit buy orders. Limit orders are placed as good-till-cancel because Trading212 has no expiry date option, so expiry happens at the next trading session after that age. Orders placed by hand are never cancelled, and a ticker with an open order isn't bought again until that order fills or is cancelled.
- `schedules.yaml` — which sessions are active and which markets they cover; a session's optional `strategies` list limits it to tickers on those strategies (e.g. a weekly session that only runs `deep_value`)

### Price cache

Completed daily bars from Yahoo Finance are cached on disk, so each run only downloads the last few
days instead of up to a year per ticker:

```
data/prices/
├── 2026-11-12/
│   ├── AAPL.csv        # one row: that day's bar for that ticker
│   └── NG.L.csv
└── 2026-11-13/
    └── ...
```

- One folder per trading date, one CSV per Yahoo ticker. Today's bar is always downloaded and never
  cached, because it changes during the day.
- When a ticker's cache covers the window a run needs, only its last 5 cached days through today are
  downloaded. If those overlap closes no longer match Yahoo's (Yahoo re-adjusts past prices after a
  split or dividend), that ticker's cache is deleted and its full history downloaded again.
- Every trading run deletes date folders older than the longest window any strategy fetches plus a
  margin (about 13 months with the default lookbacks). Only folders named `YYYY-MM-DD` are ever deleted.
- `data/` is gitignored. Set `T2D2_DATA_DIR` to keep it elsewhere (the cache goes in
  `$T2D2_DATA_DIR/prices`).

The first run after a fresh install downloads full histories; later runs are incremental. The cache
is always safe to delete; the next run just downloads full histories again:

```bash
rm -rf data/prices
```

---

## Deployment

t2-d2 is deployed with t2-hq's `bin/t2-deploy`, which checks out a release tag in
`$T2_APPS/t2-d2`, builds its virtual environment and installs the systemd user units in
`deploy/systemd/`:

```bash
# From the t2-hq checkout
bin/t2-deploy release t2-d2 v0.4.0   # tag a clean, tested main and push the tag
bin/t2-deploy deploy t2-d2           # deploy the newest tag
bin/t2-deploy status
```

The units are rendered from the configured `schedules.yaml` by `deploy/systemd/render.py`, from
the folder that `T2_CONFIG_DIR` names in the deploy's environment: one
`t2d2@.service` that runs a session, and one `t2d2-<session>.timer` per enabled session. A session
missed while the machine was off or asleep is skipped rather than fired late. Deployed runs keep
the price cache in `var/data`. Whether they place real orders is decided by `DRY_RUN` in the app's
`.env`, as for a manual run.

`bin/t2-deploy` refuses to install the user units while system units from [install.md](install.md)
exist, so a session can never be scheduled twice. To move from system units to the deploy:

```bash
for t in /etc/systemd/system/t2d2-*.timer; do sudo systemctl disable --now "$(basename "$t")"; done
sudo rm /etc/systemd/system/t2d2-*.timer /etc/systemd/system/t2d2@.service
sudo systemctl daemon-reload
```

The deploy never creates, reads or edits `.env`. If `T2_CONFIG_DIR` is set in the deploy's environment, it
is also written into the service, where it takes precedence over the one in `.env`, so the timers and the
sessions they start use the same folder. Write `$T2_APPS/t2-d2/.env` from `.env.example`
first, or the deploy stops before enabling anything.

## Environment Variables

| Variable                  | Description                                  |
|---------------------------|----------------------------------------------|
| `T212_API_KEY`            | Trading212 API key                           |
| `T212_BASE_URL`           | `https://live.trading212.com` or demo URL    |
| `T2_CONFIG_DIR`           | Private configuration folder, such as `../t2-config` (see [Configuration](#configuration)) |
| `DRY_RUN`                 | `true` (default) simulates without placing orders; `false` places real orders. Overridden by `--dry-run` / `--no-dry-run` |
| `TELEGRAM_BOT_TOKEN`      | Optional. Telegram bot token from @BotFather; with `TELEGRAM_CHAT_ID`, sends a message per executed trade (or "no trades today") and a daily wrap summary |
| `T2D2_DATA_DIR`           | Optional. Folder for cached market data (default: `data/` in the repo); prices go in `prices/` inside it (see [Price cache](#price-cache)) |
| `T2_RUNS_DIR`             | Where run reports go (default `var/runs`) |
| `T2_LOCK_DIR`             | Where the run and Trading212 locks live (default `/run/user/<uid>/t2`) |
| `T2_T212_LOCK_TIMEOUT`    | Seconds to wait for the shared Trading212 lock before skipping (default `600`) |
| `TELEGRAM_CHAT_ID`        | Optional. Chat to send trade messages to (see [Telegram Notifications](#telegram-notifications)) |

---

## Disclaimer

This software is for personal educational use. Automated trading carries significant financial risk. Past performance of any strategy does not guarantee future results. Always understand and accept the risks before deploying with real money.

## License

[MIT](LICENSE)
