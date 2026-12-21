# Agent Budget Guard

Agent Budget Guard is a local command-line tool for reviewing token usage recorded by the Codex CLI. It imports usage records from Codex session files into a SQLite ledger, then summarizes usage, shows a terminal dashboard, compares monthly tokens with a configured limit, and exports token counts to CSV.

It is intended to make coding-agent usage easier to inspect and track over time. It does not read or export prompt and response text.

## Features

- **Codex usage import:** Reads token usage records from `~/.codex/sessions` and avoids importing the same rollout record more than once.
- **SQLite usage ledger:** Stores imported usage locally in `.agent-budget-guard/codex_usage.sqlite` in the project directory.
- **Terminal dashboard:** Shows record, input, cached input, and output totals, per-model totals, and an estimated API-equivalent cost when pricing is available.
- **Local web dashboard:** Serves aggregate Codex token totals, monthly budget status, and a seven-date input/output chart at `http://127.0.0.1:8000`.
- **Seven-day chart:** Shows input and output token bars for the seven-day window ending on the latest timestamped usage date, in UTC.
- **Monthly token budget alerts:** Configure a monthly input-plus-output token limit. The dashboard and budget status command report a warning at 80% and an exceeded state at 100%. Monthly totals use timestamped records in the current UTC calendar month.
- **CSV export:** Writes timestamp, UTC date, model, and token counts from the SQLite ledger to a spreadsheet-friendly CSV file.
- **Hosted accounts:** Public landing page, browser-based signup/login, private per-account dashboard, token-only usage import, and per-account monthly budgets with 80% warning and 100% exceeded states.
- **CLI-to-cloud sync:** Generate a per-account sync token in the private dashboard and run `python -m agent_budget_guard.cli cloud-sync` to import local Codex sessions and upload token-only usage to the hosted account.

## Cost estimates and privacy

Token counts are imported from local Codex CLI usage records. Any displayed cost is an API-equivalent estimate calculated from the local pricing JSON supplied by the user. It is not an actual ChatGPT subscription charge, invoice, or billing record; missing model or cached-token prices can make an estimate incomplete or unavailable.

The ledger and budget configuration are stored locally. The importer reads usage metadata and token counts; prompts and messages are not exported. CSV export contains usage metadata and counts only, not conversation content. `export-bundle` writes only event IDs (as opaque hashes), timestamps, model names, and token counts. The `cloud-sync` command explicitly uploads this token-only bundle over HTTPS; it does not run in the background. Bundle files are created with owner-only permissions where supported.

When the FastAPI app is created with hosted mode enabled, usage import is available at `POST /api/me/usage/import`. It requires a valid hosted session, the CSRF token cookie/header, and a same-origin HTTPS request. The endpoint accepts only version 1 token-only JSON bundles and assigns records to the authenticated account; it never reads server-side Codex files. The private dashboard includes a manual JSON bundle upload UI; there is no automatic CLI upload. Hosted monthly budgets are stored per account and use timestamped input-plus-output tokens for the current UTC month; dashboard status changes at 80% and 100%.

### Docker demo

The Docker image runs only the dashboard in demo mode with synthetic sample usage. Demo mode does not read Codex session files, the SQLite ledger, or the budget configuration; the sync endpoint is disabled. The image runs as a non-root user and includes no host data mounts. Compose binds the dashboard to `127.0.0.1:8000` on the host for local testing.

### Hosted account deployment

Hosted mode enables a public landing page, browser-based signup/login, private per-account dashboards, manual usage-bundle import, CLI-to-cloud sync tokens, and per-account monthly token budgets. It requires HTTPS at a trusted reverse proxy; secure cookies and same-origin CSRF checks intentionally reject plain HTTP requests. The application port is bound to host loopback and must not be exposed directly to the internet.

```bash
sudo mkdir -p data
sudo chown 10001:10001 data
docker compose -f compose.hosted.yaml up -d --build
```

Configure a reverse proxy with a valid TLS certificate to proxy to `http://127.0.0.1:8000`, preserve the `Host` header, and set `X-Forwarded-Proto: https`. An Nginx example is provided at `deploy/nginx-agent-budget-guard.conf.example`; replace `YOUR_DOMAIN` and configure TLS before enabling it. The hosted Compose file trusts forwarded headers, so keep port 8000 loopback-only and accept traffic only through that trusted proxy. Back up `data/hosted.sqlite` regularly and protect the backup. Run `bash deploy/backup-hosted-db.sh` from the project root to create a SQLite-consistent backup under `backups/` (14-day local retention by default); copy backups off the server as well. The database contains account email addresses, password hashes, sessions, and imported usage metadata.

For a non-Docker run, start hosted mode with `python -m agent_budget_guard.cli web --host 127.0.0.1 --port 8000 --hosted-mode --hosted-database /secure/path/hosted.sqlite` behind the same kind of HTTPS reverse proxy. The hosted database must be separate from the local personal usage ledger. After creating an account, open the private dashboard, choose **Generate sync token**, and copy the token immediately. On the computer running Codex, install the package and run:

```bash
export AGENT_BUDGET_GUARD_SYNC_TOKEN="YOUR_ONE_TIME_TOKEN"
python -m agent_budget_guard.cli cloud-sync --url https://YOUR-DOMAIN
```

The command imports the latest local Codex session usage before uploading. It is safe to run repeatedly because records are deduplicated. Keep the sync token private; generate a replacement in the dashboard if it is exposed.

Build the image and start the dashboard from the project root:

```bash
docker compose build
docker compose up
```

Open <http://127.0.0.1:8000>. Stop the dashboard with `Ctrl+C`, or run `docker compose down` from another terminal. The Dockerfile sets `AGENT_BUDGET_GUARD_DEMO=true` and starts the existing `web` CLI command on `0.0.0.0:8000` inside the container. The Compose configuration does not mount Codex sessions, personal SQLite databases, or budget configuration.

For normal local use outside Docker, the web command remains in local mode by default and binds to `127.0.0.1`:

```bash
python -m agent_budget_guard.cli web
```

## Tech stack

- Python 3
- Typer for the CLI and Rich for terminal output
- SQLite and Python's standard library for local storage, JSONL parsing, and CSV export
- `unittest` tests, runnable through `pytest`

## Installation

From the project root on macOS or Linux, create and activate a virtual environment, then install the listed dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

The project currently has no package installer or console-script entry point. Run commands from the project root with `python -m agent_budget_guard.cli`; the dashboard displays this exact form for cloud sync.

### Optional pricing file

To see cost estimates, create `~/.agent-budget-guard/pricing.json`. Keys must match model names in the imported usage records. Prices are per million tokens; cached input pricing is optional unless cached tokens are present and you want a complete estimate.

```json
{
  "model-name": {
    "input_per_1m": 1.0,
    "cached_input_per_1m": 0.5,
    "output_per_1m": 4.0
  }
}
```

No pricing file is included in the repository. The dashboard can still show token usage without one.

## CLI commands

Run `python -m agent_budget_guard.cli --help` for the root help and `python -m agent_budget_guard.cli COMMAND --help` for command options. These are the commands implemented by the current CLI:

| Command | Purpose |
| --- | --- |
| `codex-usage` | Import local Codex session usage and print aggregate token totals and estimated cost. |
| `dashboard` | Display ledger totals, available monthly budget status, daily usage, and the chart. |
| `web` | Start the local read-only web dashboard on `127.0.0.1` (default port `8000`). |
| `budget --tokens COUNT` | Save a positive monthly input-plus-output token budget. |
| `budget-status` | Show current UTC month's usage against the configured budget. |
| `export` | Export token-only usage records as CSV. |
| `export-bundle` | Write a portable version 1 JSON bundle of normalized token-only usage records. |
| `record MODEL INPUT OUTPUT` | Append a manually supplied usage event to the separate JSONL usage file. |
| `status` | Compare manually recorded JSONL usage with a dollar budget using the pricing file. |
| `run COMMAND...` | Run a subprocess and return its exit status. The `--max-cost` option currently prints a limit but does not measure or stop the subprocess based on cost. |

Examples (run from the project root):

```bash
python -m agent_budget_guard.cli codex-usage
python -m agent_budget_guard.cli dashboard
python -m agent_budget_guard.cli web
python -m agent_budget_guard.cli web --port 8080
python -m agent_budget_guard.cli budget --tokens 1000000
python -m agent_budget_guard.cli budget-status
python -m agent_budget_guard.cli export --format csv --output codex-usage.csv
python -m agent_budget_guard.cli export-bundle --output codex-usage-bundle.json
```

The Codex commands use `~/.codex/sessions` as their import source and `.agent-budget-guard/codex_usage.sqlite` as their ledger by default. `dashboard`, `budget-status`, `export`, and `export-bundle` accept `--database` to select another ledger. `export-bundle` accepts `--output` to choose the JSON file path. `dashboard` and the budget commands also accept `--config-file`; `codex-usage` and `dashboard` accept `--pricing-file`. Use each command's `--help` to see the exact options.

`record` and `status` use a separate JSONL file at `~/.agent-budget-guard/usage.jsonl`; `status` requires a pricing JSON file and accepts `--budget` and `--pricing-file` options.

## Example output

The following output is **illustrative sample data**, not output from a real account. Exact totals, cost, and chart bars depend on the local ledger and pricing file.

```text
Codex usage dashboard
Codex records: 18
Input tokens: 184200
Cached input tokens: 62100
Output tokens: 32750
Monthly token budget status
Monthly token budget: 1000000
Current month input + output tokens: 216950
Remaining tokens: 783050
Percentage used: 21.7%
Monthly token usage is below 80% of the budget.
Estimated API-equivalent cost: $0.384200
example-model: input=184200, cached_input=62100, output=32750
Daily Codex Usage (UTC)
Date | Input tokens | Cached input tokens | Output tokens | Records
2026-11-27 | 42000 | 16000 | 8500 | 5
2026-11-26 | 31800 | 9400 | 6200 | 4
Daily token chart (UTC)
I = input, O = output
2026-11-27 I ████████████████████ 42000 | O ████ 8500
2026-11-26 I ███████████████ 31800 | O ██ 6200
```

An **illustrative CSV excerpt** (the exported file includes a header and one row per usage record):

```csv
event_timestamp_utc,date_utc,model,input_tokens,cached_input_tokens,output_tokens,total_tokens
2026-11-27T09:15:00Z,2026-11-27,example-model,12000,4000,2500,14500
2026-11-26T16:42:00Z,2026-11-26,example-model,8500,2000,1800,10300
```

## Tests

With the virtual environment active and dependencies installed, run the test suite from the project root:

```bash
python -m pytest
```

## Roadmap

- Add optional scheduled/background CLI-to-cloud synchronization.
- Add enforceable runtime cost limits for monitored subprocesses.
- Complete production deployment hardening, backups, and live end-to-end verification.
- Continue refining setup guidance and usage reports.

## Contributing

Contributions are welcome. Please keep changes focused, document behavior that users can verify from the CLI, and include or update tests when changing functionality. Before opening a pull request, run `python -m pytest` and review `git diff --check`.
