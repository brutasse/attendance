# Personio Attendance Bot

Headless browser automation for filing attendance on Personio. Imports Personio cookies from your Firefox profile into Playwright's Chromium to reuse your existing session.

## Setup

### 1. Install uv (if not already installed)

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### 2. Install dependencies

```bash
uv sync
```

### 3. Install Playwright browsers

```bash
uv run playwright install chromium
```

### 4. Log in to Personio in Firefox

Every run, the bot reads Personio cookies from your Firefox profile and imports them into the browser. The profile is auto-detected in `~/.mozilla/firefox` (`PERSONIO_FIREFOX_PROFILE` env var to override). Log in to Personio in Firefox at least once first.

## Configuration

Edit `config.yaml`:

```yaml
employee_id: 12345678

projects:
  - time_split: 60
    personio_project: "Soup"

  - time_split: 40
    personio_project: "Pasta"
```

- `employee_id`: Your employee ID in Personio
- `projects`: List of projects with `time_split` (%) and `personio_project` (exact or fuzzy-matched name from Personio)
- `time_split` values must total 100%
- Projects must be leaves: a Personio project with sub-projects is rejected - name a sub-project instead

The config path can also be set with the `PERSONIO_CONFIG` env var; `PERSONIO_CONFIG_DIR` overrides where `projects_state.json` is read from.

### Refreshing project list

Before first run or after Personio project changes:

```bash
uv run personio refresh-projects
```

This fetches available projects from Personio and saves them to `projects_state.json`. The bot uses this for fuzzy matching your config project names against actual Personio projects.

## Usage

### Backfill missing attendance

```bash
# Backfill missing days (default: headed mode)
uv run personio backfill

# Dry run - show what would be filled without making changes
uv run personio backfill --dry-run

# Backfill a specific month (e.g. one older than last month)
uv run personio backfill --month 2026-07

# Run in headless mode
uv run personio backfill --headless

# Use visible browser for debugging
uv run personio backfill --headed

# Specify custom config file
uv run personio backfill --config /path/to/config.yaml

# Record a DOM snapshot per interaction step (for replay/post-mortem)
uv run personio backfill --record diagnostics/backfill/rec
```

### How it works

1. **Date range**: Automatically covers last month and current month up to today; `--month YYYY-MM` targets a single month (clamped to today)
2. **Page parsing**: Parses all rows from monthly view to determine current state (no local state)
3. **Missing days**: Identifies clickable days under 8h (empty or partially filled; locked rows are skipped)
4. **Project dispatch**: Counts existing project assignments from page, then fills to match `time_split` percentages
5. **Filling**: Opens the day, sets 08:00-16:00 (types into the time spinbuttons, Tab as fallback), picks the assigned project, saves
6. **Verified**: After filling, the month is re-parsed; if final per-project counts don't match the targets, the run exits 1 with "Goal not met (drift detected)"
7. **Idempotent**: Re-running only fills new missing days; percentages stay correct by counting what's already on page

### Example output

```
Tenant: chefkitchen
Employee: 12345678
Projects: ['Soup', 'Pasta']
DRY RUN - no changes will be made

Days found: 31

2026-07:
  Missing days: 23
  Existing (from page):
    Soup: 12
    Pasta: 8
  Target (after fill):
    Soup: 32
    Pasta: 21

2026-08:
  Missing days: 8
  Existing (from page):
    Soup: 2
    Pasta: 1
  Target (after fill):
    Soup: 7
    Pasta: 4

Allocation:
  2026-07-01 -> Soup
  2026-07-02 -> Pasta
  ...

Dry run complete - no changes made.
```

### Verifying the backfill step by step (`--stop-before`)

Run a real backfill that stops before one distinct page interaction, captures
the DOM at that moment, and verifies via unit tests that the next interaction
will work on the captured state:

```bash
# Stop before the first occurrence of ACTION (exit code 3)
uv run personio backfill --stop-before open_row --barrier-dir diagnostics/backfill/barrier

# Verify the capture: re-capture stability, next-action precondition,
# and consistency with the last executed step
BARRIER_DIR=diagnostics/backfill/barrier uv run pytest tests/test_barrier_capture.py -q
```

The capture dir holds `capture.html` (frozen DOM), `state.json` (structured
state), `steps.jsonl` (interactions executed in this run) and `barrier.json`
(stop/next/done pointers). Move on with `jq -r .next
diagnostics/backfill/barrier/barrier.json` and repeat per distinct action,
in order: `load_month`, `read_entry`, `close_panel`, `open_row`,
`add_period`, `set_start_time`, `set_end_time`, `open_project`,
`pick_project`, `save`, `confirm`, `verify_month`. If an action never occurs,
the run exits 0 and the loop skips it.

## Session Expired

If your Personio session has expired:

1. Open Firefox manually
2. Navigate to Personio and log in
3. Re-run the bot - it will extract the updated session

The bot will detect expired sessions and display an error message.

## Testing

Run tests to ensure the browsing logic is robust:

```bash
uv run pytest
```

### Linting

CI enforces ruff; check locally with:

```bash
uv run ruff check personio_bot
uv run ruff format --check personio_bot
```

### Capturing DOM Snapshots

Tests run against the checked-in fixtures in `tests/fixtures/`, not against
freshly captured pages. To capture a live snapshot for manual inspection
(open it in a browser) or as a starting point for a new fixture:

```bash
uv run personio capture-snapshot --output tests/fixtures/my_snapshot.html
```

`--start-date YYYY-MM-DD` targets a specific month (default: 1st of last month).

## License

MIT
