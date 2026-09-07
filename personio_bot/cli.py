import sys

import click

from .browser import (
    BrowserManager,
    CookieExtractionError,
    get_personio_tenant,
    resolve_firefox_profile,
)
from .config import ConfigError, get_employee_id, get_projects, load_config
from .domstate import BarrierHit, StepRecorder
from .personio import (
    ACTIONS,
    DriftError,
    SessionExpiredError,
    month_range,
    run_backfill,
)


@click.group()
def cli():
    """Personio Attendance Bot - Headless browser automation for Personio."""


main = cli


@cli.command()
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what would be filled without making changes",
)
@click.option(
    "--headed",
    is_flag=True,
    default=False,
    help="Launch visible browser for debugging",
)
@click.option(
    "--headless",
    is_flag=True,
    default=False,
    help="Run in headless mode (default: headed)",
)
@click.option(
    "--config",
    type=click.Path(exists=True),
    default=None,
    help="Path to config file",
)
@click.option(
    "--record",
    type=click.Path(),
    default=None,
    metavar="DIR",
    help="Record a DOM snapshot per interaction step into DIR",
)
@click.option(
    "--stop-before",
    type=str,
    default=None,
    metavar="ACTION",
    help=(
        "Stop before the first occurrence of ACTION, capture the DOM in "
        "--barrier-dir, and exit 3. Actions: " + ", ".join(ACTIONS)
    ),
)
@click.option(
    "--barrier-dir",
    type=click.Path(),
    default=None,
    metavar="DIR",
    help="Directory for the barrier capture (default: diagnostics/backfill/barrier)",
)
@click.option(
    "--month",
    type=str,
    default=None,
    metavar="YYYY-MM",
    help="Backfill a specific month instead of the default last-month-to-today range",
)
def backfill(
    dry_run: bool,
    headed: bool,
    headless: bool,
    config: str | None,
    record: str | None,
    stop_before: str | None,
    barrier_dir: str | None,
    month: str | None,
):
    try:
        cfg = load_config(config)
    except ConfigError as e:
        click.echo(f"Config error: {e}", err=True)
        sys.exit(1)

    if stop_before is not None and stop_before not in ACTIONS:
        click.echo(
            f"Error: unknown action {stop_before!r}. Valid: {', '.join(ACTIONS)}",
            err=True,
        )
        sys.exit(1)
    if stop_before is not None and dry_run:
        click.echo("Error: --stop-before requires a real run (no --dry-run)", err=True)
        sys.exit(1)
    if stop_before is not None and barrier_dir is None:
        barrier_dir = "diagnostics/backfill/barrier"

    date_range = None
    if month is not None:
        try:
            date_range = month_range(month)
        except ValueError as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)

    employee_id = get_employee_id(cfg)
    projects = get_projects(cfg)

    try:
        tenant = get_personio_tenant(resolve_firefox_profile())
    except CookieExtractionError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    is_headless = headless or not headed

    click.echo(f"Tenant: {tenant}")
    click.echo(f"Employee: {employee_id}")
    click.echo(f"Projects: {[p['personio_project'] for p in projects]}")
    if date_range is not None:
        click.echo(f"Range: {date_range[0].isoformat()} .. {date_range[1].isoformat()}")
    if dry_run:
        click.echo("DRY RUN - no changes will be made")
    if stop_before:
        click.echo(f"Stopping before first {stop_before}; barrier dir: {barrier_dir}")
    elif record:
        click.echo(f"Recording DOM steps to {record}")

    if stop_before:
        recorder = StepRecorder(barrier_dir)
    elif record:
        recorder = StepRecorder(record)
    else:
        recorder = None
    try:
        with BrowserManager(headless=is_headless) as browser_mgr:
            page = browser_mgr.new_page()

            results = run_backfill(
                page=page,
                tenant=tenant,
                employee_id=employee_id,
                projects=projects,
                dry_run=dry_run,
                recorder=recorder,
                stop_before=stop_before,
                barrier_dir=barrier_dir,
                date_range=date_range,
            )

            click.echo(f"\nDays found: {results['days_found']}")

            if dry_run and "month_summaries" in results:
                for summary in results["month_summaries"]:
                    click.echo(f"\n{summary['month']}:")
                    click.echo(f"  Missing days: {summary['missing_days']}")
                    click.echo("  Existing (from page):")
                    for proj, count in summary["existing_counts"].items():
                        if count > 0:
                            click.echo(f"    {proj}: {count}")
                    click.echo("  Target (after fill):")
                    for proj, count in summary["target_counts"].items():
                        click.echo(f"    {proj}: {count}")

            if dry_run and "allocation" in results:
                click.echo("\nAllocation:")
                for alloc in results["allocation"]:
                    click.echo(f"  {alloc['displayed']} -> {alloc['project']}")

            if not dry_run:
                click.echo(f"Days filled: {results['days_filled']}")
                click.echo(f"Days failed: {results['days_failed']}")

                if results.get("results"):
                    click.echo("\nDetails:")
                    for r in results["results"]:
                        status_symbol = "✓" if r["status"] == "filled" else "✗"
                        click.echo(f"  {status_symbol} {r['date']} -> {r['project']}")
            else:
                click.echo("\nDry run complete - no changes made.")

    except BarrierHit as e:
        click.echo(f"\nBARRIER before {e.action} (occurrence: {e.meta or '-'})")
        click.echo(f"NEXT {e.next_action}")
        click.echo(f"done: {', '.join(e.done) if e.done else '-'}")
        click.echo(f"capture: {e.barrier_dir}")
        sys.exit(3)
    except DriftError as e:
        click.echo(f"\nGoal not met (drift detected): {e}", err=True)
        sys.exit(1)
    except SessionExpiredError as e:
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)
    except CookieExtractionError as e:
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)
    except FileNotFoundError as e:
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"\nUnexpected error: {e}", err=True)
        sys.exit(1)
    finally:
        if recorder is not None:
            recorder.close()


@cli.command()
@click.option(
    "--headed",
    is_flag=True,
    default=False,
    help="Launch visible browser for debugging",
)
@click.option(
    "--headless",
    is_flag=True,
    default=False,
    help="Run in headless mode (default: headed)",
)
@click.option(
    "--config",
    type=click.Path(exists=True),
    default=None,
    help="Path to config file",
)
@click.option(
    "--record",
    type=click.Path(),
    default=None,
    metavar="DIR",
    help="Record a DOM snapshot per interaction step into DIR",
)
def refresh_projects(
    headed: bool,
    headless: bool,
    config: str | None,
    record: str | None,
):
    try:
        cfg = load_config(config)
    except ConfigError as e:
        click.echo(f"Config error: {e}", err=True)
        sys.exit(1)

    try:
        tenant = get_personio_tenant(resolve_firefox_profile())
    except CookieExtractionError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    employee_id = get_employee_id(cfg)
    if not employee_id:
        click.echo("Error: employee_id not found in config", err=True)
        sys.exit(1)

    is_headless = headless or not headed

    click.echo("Refreshing project list...")
    click.echo(f"Tenant: {tenant}")
    click.echo(f"Employee: {employee_id}")
    if record:
        click.echo(f"Recording DOM steps to {record}")

    recorder = StepRecorder(record) if record else None
    try:
        with BrowserManager(headless=is_headless) as browser_mgr:
            page = browser_mgr.new_page()

            from .personio import refresh_project_list

            state = refresh_project_list(
                page=page,
                tenant=tenant,
                employee_id=employee_id,
                recorder=recorder,
            )

            click.echo(f"\nFound {len(state['projects'])} projects:")
            for proj in sorted(state["projects"], key=lambda p: p["name"]):
                if proj.get("parent"):
                    click.echo(f"  {proj['name']} (parent: {proj['parent']})")
                else:
                    click.echo(f"  {proj['name']}")
            click.echo("\nSaved to projects_state.json")

    except SessionExpiredError as e:
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)
    except CookieExtractionError as e:
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)
    except FileNotFoundError as e:
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"\nUnexpected error: {e}", err=True)
        sys.exit(1)
    finally:
        if recorder is not None:
            recorder.close()


@cli.command()
@click.option(
    "--headed",
    is_flag=True,
    default=False,
    help="Launch visible browser for debugging",
)
@click.option(
    "--headless",
    is_flag=True,
    default=False,
    help="Run in headless mode (default: headed)",
)
@click.option(
    "--config",
    type=click.Path(exists=True),
    default=None,
    help="Path to config file",
)
@click.option(
    "--output",
    type=click.Path(),
    default="tests/fixtures/attendance_snapshot.html",
    help="Output file for the HTML snapshot",
)
@click.option(
    "--start-date",
    type=str,
    default=None,
    help="Start date for the snapshot (YYYY-MM-DD, defaults to last month)",
)
def capture_snapshot(
    headed: bool,
    headless: bool,
    config: str | None,
    output: str,
    start_date: str | None,
):
    try:
        cfg = load_config(config)
    except ConfigError as e:
        click.echo(f"Config error: {e}", err=True)
        sys.exit(1)

    try:
        tenant = get_personio_tenant(resolve_firefox_profile())
    except CookieExtractionError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    employee_id = get_employee_id(cfg)
    if not employee_id:
        click.echo("Error: employee_id not found in config", err=True)
        sys.exit(1)

    if start_date:
        from datetime import date

        try:
            date.fromisoformat(start_date)
        except ValueError:
            click.echo(f"Invalid date format: {start_date}. Use YYYY-MM-DD", err=True)
            sys.exit(1)

    is_headless = headless or not headed

    click.echo("Capturing DOM snapshot...")
    click.echo(f"Tenant: {tenant}")
    click.echo(f"Employee: {employee_id}")
    click.echo(f"Output: {output}")

    try:
        with BrowserManager(headless=is_headless) as browser_mgr:
            page = browser_mgr.new_page()

            from datetime import date

            if not start_date:
                # Default to last month
                today = date.today()
                start_of_this_month = today.replace(day=1)
                if start_of_this_month.month == 1:
                    start_date_obj = start_of_this_month.replace(
                        year=start_of_this_month.year - 1, month=12
                    )
                else:
                    start_date_obj = start_of_this_month.replace(
                        month=start_of_this_month.month - 1
                    )
                start_date = start_date_obj.isoformat()

            base_url = f"https://{tenant}.app.personio.com"
            url = (
                f"{base_url}/attendance/employee/{employee_id}"
                f"?hideEmployeeHeader=true&viewMode=monthly"
                f"&startDate={start_date}"
            )

            page.goto(url)
            page.wait_for_timeout(10000)  # Wait for page to load

            # Ensure we're logged in
            if "/login" in page.url:
                click.echo(
                    "Error: Session expired. Please log in to Personio in Firefox first.",
                    err=True,
                )
                sys.exit(1)

            html_content = page.content()

            import os

            os.makedirs(os.path.dirname(output), exist_ok=True)
            with open(output, "w", encoding="utf-8") as f:
                f.write(html_content)

            click.echo(f"Snapshot saved to {output}")
            click.echo(f"Size: {len(html_content)} characters")

    except SessionExpiredError as e:
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)
    except CookieExtractionError as e:
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)
    except FileNotFoundError as e:
        click.echo(f"\nError: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"\nUnexpected error: {e}", err=True)
        sys.exit(1)
