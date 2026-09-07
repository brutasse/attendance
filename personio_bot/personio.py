import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from .dispatch import allocate_targets, next_project
from .domstate import (
    SELECTORS,
    BarrierHit,
    PageState,
    StepFailedError,
    StepRecorder,
    capture_page_state,
    wait_for,
    write_barrier_capture,
)
from .parser import (
    extract_date_from_time_element,
    is_missing_day,
    parse_hours_from_text,
    parse_project_from_combobox_text,
)

START_TIME = "08:00"
END_TIME = "16:00"
# On the live page the <time datetime> attr is one day behind the date the grid
# displays (displayed = attr + 1). The emulated test page has no such offset.
LIVE_DAY_OFFSET = 1

# The distinct page interactions of a backfill, in execution order. The
# barrier protocol (--stop-before) stops once per distinct action, on its
# first occurrence.
ACTIONS = [
    "load_month",
    "read_entry",
    "close_panel",
    "open_row",
    "add_period",
    "set_start_time",
    "set_end_time",
    "open_project",
    "pick_project",
    "save",
    "confirm",
    "verify_month",
]


class SessionExpiredError(Exception):
    pass


class DriftError(Exception):
    """A month's final DOM state does not match the allocation goal."""


class DayState:
    def __init__(
        self,
        day: int,
        month: int,
        year: int,
        hours: float,
        project: str | None,
        is_missing: bool,
        start: str | None = None,
        end: str | None = None,
        displayed: date | None = None,
    ):
        self.date = date(year, month, day)
        self.displayed = displayed if displayed is not None else date(year, month, day)
        self.hours = hours
        self.project = project
        self.is_missing = is_missing
        self.start = start
        self.end = end


STATE_FILE = Path(__file__).parent.parent / "projects_state.json"


def get_project_state_path() -> Path:
    config_dir = os.environ.get("PERSONIO_CONFIG_DIR")
    if config_dir:
        return Path(config_dir) / "projects_state.json"
    return STATE_FILE


def _record_step(recorder, page: Page, step: str, **meta) -> None:
    if recorder is not None:
        recorder.record(step, page, capture_page_state(page), **meta)


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")[:40] or "parent"


def refresh_project_list(
    page: Page, tenant: str, employee_id: int, recorder: StepRecorder | None = None
) -> dict[str, Any]:
    base_url = f"https://{tenant}.app.personio.com"
    # Start from last month to ensure we can find missing days
    today = date.today()
    start_date = today.replace(day=1)
    if start_date.month == 1:
        start_date = start_date.replace(year=start_date.year - 1, month=12)
    else:
        start_date = start_date.replace(month=start_date.month - 1)

    url = (
        f"{base_url}/attendance/employee/{employee_id}"
        f"?hideEmployeeHeader=true&viewMode=monthly"
        f"&startDate={start_date.isoformat()}"
    )

    page.goto(url)
    page.wait_for_timeout(10000)

    # Try multiple selectors for the grid
    grid = page.query_selector("[class*=AttendanceTimeCardsLayout-module__grid]")
    if not grid:
        grid = page.query_selector("[class*=AttendanceTimeGrid]")
    if not grid:
        grid = page.query_selector("[class*=AttendanceGrid]")
    if not grid:
        grid = page.query_selector("div[class*=grid]")

    if not grid:
        raise ValueError("Could not find attendance grid")

    rows = grid.query_selector_all(":scope > div")

    # Always prefer clicking on a 0h/8h row (missing attendance)
    missing_rows = [row for row in rows if "0h/8h" in row.inner_text()]

    clicked = False
    if missing_rows:
        for row in missing_rows:
            cursor = row.evaluate("el => window.getComputedStyle(el).cursor")
            if cursor == "pointer":
                row.click()
                clicked = True
                break

    if not clicked:
        # Fallback to any row with "/8h"
        for row in rows:
            if "/8h" in row.inner_text():
                cursor = row.evaluate("el => window.getComputedStyle(el).cursor")
                if cursor == "pointer":
                    row.click()
                    break

    page.wait_for_timeout(3000)

    _record_step(recorder, page, "open_panel")

    select_trigger = page.query_selector("text=Select a project")
    if not select_trigger:
        select_trigger = page.query_selector("[role=combobox]")
    if not select_trigger:
        select_trigger = page.query_selector("input[placeholder*=project]")
    if not select_trigger:
        select_trigger = page.query_selector("input[aria-label*=project]")
    if not select_trigger:
        select_trigger = page.query_selector("[class*=ProjectSelect]")
    if not select_trigger:
        select_trigger = page.query_selector("[class*=Project]")

    if select_trigger:
        select_trigger.click()
    try:
        page.wait_for_selector(SELECTORS["option"], timeout=10000)
    except PlaywrightTimeout:
        raise ValueError("Project dropdown did not open (no options appeared)")

    _record_step(
        recorder, page, "open_combobox", trigger_found=select_trigger is not None
    )

    # Personio removes the whole edit panel from the DOM on Cancel, so the
    # dropdown can only be opened once per panel: expand every group in
    # place, in a single pass, without closing the panel.
    EXPAND_TOGGLE = '[data-test-id="time-period-row-project-picker-expand-toggle"]'
    projects: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    errors: list[str] = []

    def collect_options(parent_name: str | None) -> list:
        added = []
        for el in page.query_selector_all(SELECTORS["option"]):
            try:
                vid = (
                    el.get_attribute("data-value")
                    or el.get_attribute("id")
                    or f"option_{len(projects)}"
                )
                if vid in seen_ids:
                    continue
                name = (el.get_attribute("aria-label") or el.inner_text()).strip()
                has_toggle = el.query_selector(EXPAND_TOGGLE) is not None
            except Exception:
                continue
            seen_ids.add(vid)
            projects.append(
                {"name": name, "parent": parent_name, "has_children": has_toggle}
            )
            added.append(el)
        return added

    def expand_group(el, depth: int) -> None:
        try:
            name = (el.get_attribute("aria-label") or el.inner_text()).strip()
        except Exception:
            return
        slug = _slug(name)
        count_before = len(page.query_selector_all(SELECTORS["option"]))
        try:
            toggle = el.query_selector(EXPAND_TOGGLE)
            if toggle is None:
                return
            el.scroll_into_view_if_needed()
            toggle.click()
        except Exception as e:
            errors.append(f"could not expand {name!r}: {e}")
            _record_step(
                recorder,
                page,
                f"expand_failed_{slug}",
                parent=name,
                depth=depth,
                error=str(e),
            )
            return

        deadline = time.monotonic() + 5.0
        grew = False
        while time.monotonic() < deadline:
            try:
                if (
                    el.get_attribute("aria-expanded") == "true"
                    and len(page.query_selector_all(SELECTORS["option"])) > count_before
                ):
                    grew = True
                    break
            except Exception:
                break
            page.wait_for_timeout(150)

        if not grew:
            try:
                expanded = el.get_attribute("aria-expanded") == "true"
            except Exception:
                expanded = False
            errors.append(
                f"no sub-projects appeared when expanding {name!r}"
                + ("" if expanded else " (the click had no effect)")
            )
            _record_step(
                recorder,
                page,
                f"expand_noop_{slug}",
                parent=name,
                depth=depth,
                aria_expanded=expanded,
            )
            return

        new_els = collect_options(name)
        _record_step(
            recorder,
            page,
            f"expand_{slug}",
            parent=name,
            depth=depth,
            options_before=count_before,
            options_after=len(page.query_selector_all(SELECTORS["option"])),
            new_options=[p["name"] for p in projects[len(projects) - len(new_els) :]],
        )
        if depth < 3:
            for child in new_els:
                expand_group(child, depth + 1)

    top_els = collect_options(None)
    _record_step(
        recorder,
        page,
        "scan_options",
        count=len(projects),
        parents=[p["name"] for p in projects if p["has_children"]],
    )

    for el in top_els:
        expand_group(el, 0)

    _record_step(
        recorder,
        page,
        "expand_done",
        count=len(projects),
        errors=errors,
    )

    cancel_btn = page.query_selector('button:has-text("Cancel")')
    if cancel_btn:
        cancel_btn.click()
    else:
        page.keyboard.press("Escape")

    _record_step(recorder, page, "close_panel")

    state = {
        "updated_at": datetime.utcnow().isoformat() + "Z",
        "projects": projects,
        "errors": errors,
    }

    state_path = get_project_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with open(state_path, "w") as f:
        json.dump(state, f, indent=2)

    return state


def load_project_state() -> dict[str, Any]:
    state_path = get_project_state_path()
    if not state_path.exists():
        return {}
    with open(state_path) as f:
        return json.load(f)


MONTH_NAMES = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
]

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

MONTH_NAME_TO_NUM = {name: i for i, name in enumerate(MONTH_NAMES, start=1)}
DAY_NAME_TO_NUM = {name: i for i, name in enumerate(DAY_NAMES, start=0)}


def _fuzzy_match(query: str, choices: list[str]) -> list[str]:
    query_lower = query.lower()
    matches = []

    for choice in choices:
        choice_lower = choice.lower()
        if query_lower in choice_lower:
            matches.append(choice)

    return matches


def _format_day_text(day: date) -> str:
    day_name = DAY_NAMES[day.weekday()]
    month_name = MONTH_NAMES[day.month - 1]
    return f"{day_name}{day.day} {month_name}"


def _vis(el) -> bool:
    if el is None:
        return False
    try:
        return el.is_visible()
    except Exception:
        return False


class PersonioClient:
    def __init__(
        self,
        page: Page,
        tenant: str,
        employee_id: int,
        recorder: StepRecorder | None = None,
        stop_before: str | None = None,
        barrier_dir: str | Path | None = None,
        day_offset: int = 0,
    ):
        self.page = page
        self.tenant = tenant
        self.employee_id = employee_id
        self.base_url = f"https://{tenant}.app.personio.com"
        self.recorder = recorder
        self.stop_before = stop_before
        self.barrier_dir = Path(barrier_dir) if barrier_dir is not None else None
        self.day_offset = day_offset
        self._done: list[str] = []
        self._barrier_fired = False

    def check_session(self) -> None:
        if "/login" in self.page.url:
            raise SessionExpiredError(
                "Session expired. Please log in manually in Firefox, then re-run."
            )

    def _build_url(self, start_date: date) -> str:
        return (
            f"{self.base_url}/attendance/employee/{self.employee_id}"
            f"?hideEmployeeHeader=true&viewMode=monthly"
            f"&startDate={start_date.isoformat()}"
        )

    # --- capture / record helpers -------------------------------------

    def _capture(self) -> PageState:
        return capture_page_state(self.page)

    def _record(self, step: str, state: PageState, **meta) -> None:
        if self.recorder is not None:
            self.recorder.record(step, self.page, state, **meta)

    def _note(self, action: str) -> None:
        if action not in self._done:
            self._done.append(action)

    def _gate(self, action: str, **meta) -> None:
        """Stop the run, with a DOM capture, before this action executes."""
        if self._barrier_fired:
            return
        if self.stop_before != action:
            self._note(action)
            return
        self._barrier_fired = True
        next_action = next(
            (a for a in ACTIONS if a not in self._done and a != action), None
        )
        write_barrier_capture(
            self.barrier_dir,
            self.page,
            self._capture(),
            action,
            next_action,
            self._done,
            **meta,
        )
        raise BarrierHit(action, self.barrier_dir, next_action, self._done, **meta)

    def _find_grid(self):
        for sel in SELECTORS["grid"]:
            try:
                grid = self.page.wait_for_selector(sel, timeout=15000)
            except PlaywrightTimeout:
                continue
            if grid is not None:
                return grid
        raise ValueError("Could not find attendance grid")

    def _find_row(self, day: date):
        grid = self._find_grid()
        expected = day.isoformat()
        for row in grid.query_selector_all(SELECTORS["row"]):
            time_el = row.query_selector(SELECTORS["time"])
            if time_el is None:
                continue
            if time_el.get_attribute("datetime") == expected:
                return row
        return None

    def locate_row(self, day: date):
        """Return the row for `day` if it is fillable (under 8h and clickable), else None."""
        row = self._find_row(day)
        if row is None:
            return None
        row_text = row.inner_text()
        hours = parse_hours_from_text(row_text)
        if hours >= 8.0:
            print(f"DEBUG fill: {day} - skipping, already full ({hours:g}h)")
            return None
        cursor = row.evaluate("el => window.getComputedStyle(el).cursor")
        if cursor != "pointer":
            print(f"DEBUG fill: {day} - skipping, row locked")
            return None
        return row

    def ensure_month_view(self, day: date) -> None:
        url = self._build_url(day.replace(day=1))
        if self.page.url != url:
            self.page.goto(url)
            self.check_session()
        else:
            self.page.wait_for_timeout(150)

    # --- atomic, verified fill steps ----------------------------------

    def open_row(self, day: date, row=None) -> PageState:
        self._gate("open_row", day=day.isoformat())
        row = row if row is not None else self.locate_row(day)
        if row is None:
            raise StepFailedError(
                "open_row", f"fillable row for {day}", self._capture()
            )
        row.click()
        iso = day.isoformat()

        def _open(s: PageState) -> bool:
            return (
                s.panel is not None and s.panel.is_open and s.panel.day in (None, iso)
            )

        state = wait_for(self.page, _open, timeout_ms=6000)
        self._record("open_row", state, day=iso)
        return state

    def _time_group(self, which: str, position: str = "first"):
        """The div[data-test-id$='.which'] group at 'first' or 'last' position."""
        groups = self.page.query_selector_all(f'div[data-test-id$=".{which}"]')
        if not groups:
            return None
        return groups[0] if position == "first" else groups[-1]

    def _group_time(self, which: str, position: str = "first") -> str | None:
        # The value lives in the input's *property*; the live page never sets
        # a value attribute on the hidden input[type=time].
        group = self._time_group(which, position)
        if group is not None:
            inp = group.query_selector("input[type=time]")
            return inp.input_value() if inp is not None else None
        # The emulated page has no period groups; read the plain input there.
        for sel in SELECTORS[f"{which}_input"]:
            for el in self.page.query_selector_all(sel):
                if _vis(el):
                    return el.input_value()
        return None

    def _project_trigger(self, position: str = "first"):
        """The project-picker combobox at 'first' or 'last' position.

        The live panel has one per work period row; the emulated page has a
        single [role=combobox] with no data-test-id, so fall back to it.
        """
        triggers = self.page.query_selector_all(
            'button[role=combobox][data-test-id="time-period-row-project-picker-trigger"]'
        )
        visible = [t for t in triggers if _vis(t)]
        if not visible:
            visible = [
                cb
                for cb in self.page.query_selector_all(SELECTORS["combobox"])
                if _vis(cb)
            ]
        if not visible:
            return None
        return visible[0] if position == "first" else visible[-1]

    def set_start_time(
        self, value: str = START_TIME, position: str = "first"
    ) -> PageState:
        self._gate("set_start_time")
        if self._group_time("start", position) == value:
            state = self._capture()
            self._record("set_start_time", state, value=value, position=position)
            return state
        ok = False
        for _ in range(2):
            self._set_time_field("start", value, tab=False, position=position)
            ok = self._group_time("start", position) == value
            if ok:
                break
        state = self._capture()
        if not ok:
            raise StepFailedError("set_start_time", f"start value == {value!r}", state)
        self._record("set_start_time", state, value=value, position=position)
        return state

    def set_end_time(self, value: str = END_TIME, position: str = "first") -> PageState:
        self._gate("set_end_time")
        if self._group_time("end", position) == value:
            state = self._capture()
            self._record("set_end_time", state, value=value, position=position)
            return state
        ok = False
        for _ in range(2):
            self._set_time_field("end", value, tab=True, position=position)
            ok = self._group_time("end", position) == value
            if ok:
                break
        state = self._capture()
        if not ok:
            raise StepFailedError("set_end_time", f"end value == {value!r}", state)
        self._record("set_end_time", state, value=value, position=position)
        return state

    def _set_time_field(
        self, which: str, value: str, tab: bool, position: str = "first"
    ) -> None:
        # The live app edits times through contenteditable spinbutton spans
        # (click a segment, type digits); the fallback is the focused input.
        group = self._time_group(which, position)
        spin = group.query_selector("[role=spinbutton]") if group else None
        if spin is not None and _vis(spin):
            spin.click()
            self.page.wait_for_timeout(50)
            self.page.keyboard.type(value.replace(":", ""))
        else:
            if tab:
                self.page.keyboard.press("Tab")
                self.page.wait_for_timeout(100)
            self.page.keyboard.type(value)
        self.page.wait_for_timeout(50)

    def open_project(self, position: str = "first") -> PageState:
        self._gate("open_project")
        trigger = self._project_trigger(position)
        if trigger is None:
            raise StepFailedError(
                "open_project", "visible project combobox", self._capture()
            )
        trigger.click()
        self.page.wait_for_timeout(150)
        state = wait_for(
            self.page,
            lambda s: s.panel is not None and s.panel.options_visible,
            timeout_ms=4000,
        )
        self._record("open_project", state, position=position)
        return state

    def add_period(self) -> PageState:
        """Click '+ Work' to append a new work period to the open panel.

        No-op (returns the current state) when the page has no such affordance,
        which is the case on the emulated test page; the single shown period is
        then the one to fill.
        """
        self._gate("add_period")
        btn = self.page.query_selector(SELECTORS["add_work"])
        if btn is None or not _vis(btn):
            state = self._capture()
            self._record("add_period", state, skipped=True)
            return state
        state0 = self._capture()
        before = len(state0.panel.starts) if state0.panel else 0
        btn.click()
        self.page.wait_for_timeout(150)
        state = wait_for(
            self.page,
            lambda s: s.panel is not None and len(s.panel.starts) > before,
            timeout_ms=4000,
        )
        self._record("add_period", state, periods_before=before)
        return state

    def pick_project(self, project: str, position: str = "first") -> PageState:
        self._gate("pick_project", project=project)
        state_file = load_project_state()
        parent = None
        for proj in state_file.get("projects", []):
            if proj.get("name") == project:
                parent = proj.get("parent")
                break

        if parent and parent != project:
            for opt in self.page.query_selector_all(SELECTORS["option"]):
                if opt.inner_text().strip() == parent:
                    chevron = opt.query_selector("svg")
                    (chevron or opt).click()
                    self.page.wait_for_timeout(300)
                    break

        clicked = False
        for opt in self.page.query_selector_all(SELECTORS["option"]):
            if opt.inner_text().strip() == project:
                opt.click()
                clicked = True
                break
        if not clicked:
            raise StepFailedError(
                "pick_project", f"option {project!r}", self._capture()
            )

        self.page.wait_for_timeout(150)
        state = wait_for(
            self.page,
            lambda s: self._project_selected_at(position, project),
            timeout_ms=4000,
        )
        self._record("pick_project", state, project=project, position=position)
        return state

    def _project_selected_at(self, position: str, project: str) -> bool:
        """True if the trigger at `position` shows `project` selected.

        With multiple period rows the panel-level capture reports the first
        picker (the pre-existing entry), so verify the exact row we filled.
        """
        trigger = self._project_trigger(position)
        if trigger is None:
            return False
        try:
            text = (
                trigger.get_attribute("data-frozen-text") or trigger.inner_text() or ""
            ).strip()
        except Exception:
            return False
        return project in [seg.strip() for seg in text.split(":")]

    @staticmethod
    def _project_selected(s: PageState, project: str) -> bool:
        """True if the panel shows `project` selected.

        The live combobox displays the full path ("Parent: Child"), so match
        against the path segments, not just the bare name.
        """
        p = s.panel.project if s.panel else None
        if not p:
            return False
        return project in [seg.strip() for seg in p.split(":")]

    def save(self, day: date) -> PageState:
        self._gate("save", day=day.isoformat())
        iso = day.isoformat()
        btn = self.page.query_selector(SELECTORS["save"])
        if _vis(btn):
            btn.click()
            self.page.wait_for_timeout(200)

        # The post-save UI varies (confirm step, panel close, or the grid cell
        # simply updating); accept any of them instead of a specific button.
        def _saved(s: PageState) -> bool:
            cell = s.days.get(iso)
            if cell is not None and cell.hours > 0:
                return True
            if s.panel is None or not s.panel.is_open:
                return True
            return s.panel.confirm_visible

        wait_for(self.page, _saved, timeout_ms=6000)

        # The grid cell updates optimistically; wait for the save request to
        # finish (the Save button leaves its loading state) so the entry is
        # actually committed, not a pending update that rolls back.
        def _settled(s: PageState) -> bool:
            btn = self.page.query_selector(SELECTORS["save"])
            if btn is None or not _vis(btn):
                return True
            try:
                return "loading" not in btn.inner_text().lower()
            except Exception:
                return True

        wait_for(self.page, _settled, timeout_ms=5000)
        state = self._capture()
        self._record("save", state, day=iso)
        return state

    def confirm(self, day: date, project: str | None = None) -> PageState:
        self._gate("confirm", day=day.isoformat(), project=project)
        iso = day.isoformat()
        btn = self.page.query_selector(SELECTORS["confirm"])
        if not _vis(btn):
            # The live flow commits the entry on Save (no separate confirm
            # step); accept that when the entry shows committed in the grid.
            state = self._capture()
            cell = state.days.get(iso)
            if cell is not None and cell.hours > 0:
                self._record("confirm", state, day=iso)
                return state
            raise StepFailedError(
                "confirm",
                "visible Confirm entry button or committed entry",
                state,
            )
        btn.click()
        self.page.wait_for_timeout(300)

        def _done(s: PageState) -> bool:
            cell = s.days.get(iso)
            return (s.panel is None or not s.panel.is_open) and (
                cell is not None and cell.hours > 0
            )

        state = wait_for(self.page, _done, timeout_ms=6000)
        self._record("confirm", state, day=iso)
        return state

    def close_panel(self) -> PageState:
        self._gate("close_panel")
        btn = self.page.query_selector(SELECTORS["cancel"])
        if _vis(btn):
            btn.click()
        else:
            self.page.keyboard.press("Escape")
        self.page.wait_for_timeout(200)
        state = wait_for(
            self.page,
            lambda s: s.panel is None or not s.panel.is_open,
            timeout_ms=4000,
        )
        self._record("close_panel", state)
        return state

    def read_day_entry(
        self, row, day: date
    ) -> tuple[str | None, str | None, str | None]:
        """Read the entry behind `row` as (project, start, end).

        Never raises: a locked row, a day without project, or a project
        unknown to the state file all yield None for that component, so one
         odd historical entry cannot stop the month parse.
        """
        self._gate("read_entry", day=day.isoformat())
        row.click()
        try:
            self.page.wait_for_selector(SELECTORS["combobox"], timeout=5000)
        except PlaywrightTimeout:
            print(f"DEBUG read_entry: {day} - panel did not open; ignoring entry")
            self._record(
                "read_entry", self._capture(), day=day.isoformat(), panel_opened=False
            )
            self._safe_close_panel()
            return None, None, None

        project, texts = self._scan_panel_project()
        if not project:
            # The project picker can render after the period-type comboboxes;
            # re-read once it is present so the project is not missed.
            try:
                self.page.wait_for_selector(SELECTORS["project_picker"], timeout=1500)
            except PlaywrightTimeout:
                pass
            project, texts = self._scan_panel_project()
        if not project:
            print(
                f"DEBUG read_entry: {day} - no known project "
                f"(combobox: {texts!r}); ignoring entry"
            )

        state = self._capture()
        panel = state.panel
        start = panel.start if panel else None
        end = panel.end if panel else None
        self._record("read_entry", state, day=day.isoformat())
        self._safe_close_panel()
        return project, start, end

    def _scan_panel_project(self) -> tuple[str | None, list[str]]:
        state = load_project_state()
        valid_projects = {
            p["name"] for p in state.get("projects", []) if not p.get("has_children")
        }
        project = None
        texts = []
        for cb in self.page.query_selector_all(SELECTORS["combobox"]):
            text = cb.inner_text().strip()
            texts.append(text)
            parsed = parse_project_from_combobox_text(text)
            if not parsed:
                continue
            for valid in valid_projects:
                if valid in parsed:
                    project = valid
                    break
            if project:
                break
        return project, texts

    def _safe_close_panel(self) -> None:
        try:
            self.close_panel()
        except BarrierHit:
            raise
        except Exception:
            self._recover()

    def _recover(self) -> None:
        """Close the open edit panel so the next day starts from a clean state."""
        try:
            state = self._capture()
            if state.panel is not None and state.panel.is_open:
                self.close_panel()
        except Exception:
            try:
                self.page.keyboard.press("Escape")
                self.page.wait_for_timeout(200)
            except Exception:
                pass

    def fill_time_entry(
        self, day: date, project: str, existing_hours: float = 0.0
    ) -> bool:
        """Fill one day by adding a full 8h/08:00-16:00 entry.

        Returns True on success, False if the day is not fillable. If the day
        already holds an entry (existing_hours > 0) a new period is added first
        ('+ Work') and that new period is filled; otherwise the panel's empty
        work period is filled.         Raises StepFailedError if an atomic step does not
        reach its expected DOM state (the panel is recovered before re-raising).
        """
        # Navigate by the *displayed* month: a day whose attr date is the
        # last of the previous month is the first row of the next month's view.
        self.ensure_month_view(day + timedelta(days=self.day_offset))
        row = self.locate_row(day)
        if row is None:
            print(f"DEBUG fill: {day} - not fillable")
            return False
        try:
            # A panel left open from a previous day is not rebound when a row
            # is clicked; close it first so open_row starts a fresh panel.
            state = self._capture()
            if state.panel is not None and state.panel.is_open:
                self.close_panel()
            self.open_row(day, row)
            position = "first"
            if existing_hours > 0:
                before = self._capture()
                before_n = len(before.panel.starts) if before.panel else 0
                self.add_period()
                after = self._capture()
                after_n = len(after.panel.starts) if after.panel else 0
                position = "last" if after_n > before_n else "first"
            self.set_start_time(START_TIME, position=position)
            self.set_end_time(END_TIME, position=position)
            self.open_project(position=position)
            self.pick_project(project, position=position)
            self.save(day)
            self.confirm(day, project)
            return True
        except BarrierHit:
            raise
        except Exception:
            self._recover()
            raise

    # --- month parsing / backfill -------------------------------------

    def get_day_states(self, month: date) -> list[DayState]:
        url = self._build_url(month)
        self.page.goto(url)
        self.check_session()
        # The load itself is the interaction; its barrier capture is the
        # rendered month page, so wait for the grid first.
        self._find_grid()
        self._note("load_month")
        self._gate("load_month", month=f"{month.year}-{month.month:02d}")
        states = self._parse_grid_states()
        self._record(
            "parse_month", self._capture(), month=f"{month.year}-{month.month:02d}"
        )
        return states

    def _parse_grid_states(self) -> list[DayState]:
        grid = self._find_grid()
        rows = grid.query_selector_all(SELECTORS["row"])

        day_states = []
        for row in rows:
            time_el = row.query_selector(SELECTORS["time"])
            if time_el is None:
                continue

            datetime_attr = time_el.get_attribute("datetime")
            if not datetime_attr:
                continue

            dt = extract_date_from_time_element(datetime_attr)
            row_text = row.inner_text()

            if "/8h" not in row_text:
                continue

            cursor = row.evaluate("el => window.getComputedStyle(el).cursor")
            hours = parse_hours_from_text(row_text)
            is_missing = is_missing_day(cursor, row_text)

            project = None
            start = None
            end = None
            if hours > 0:
                project, start, end = self.read_day_entry(row, dt)

            day_states.append(
                DayState(
                    day=dt.day,
                    month=dt.month,
                    year=dt.year,
                    hours=hours,
                    project=project,
                    is_missing=is_missing,
                    start=start,
                    end=end,
                    displayed=dt + timedelta(days=self.day_offset),
                )
            )

        return day_states

    def backfill_month(
        self,
        month_start: date,
        projects: list[dict[str, Any]],
        end_date: date | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        month_key = f"{month_start.year}-{month_start.month:02d}"
        states = self.get_day_states(month_start)

        editable_missing = [ds for ds in states if ds.is_missing]
        if end_date is not None:
            editable_missing = [
                ds for ds in editable_missing if ds.displayed <= end_date
            ]
        editable_missing.sort(key=lambda ds: ds.date)

        order: list[str] = []
        splits: dict[str, int] = {}
        for p in projects:
            res = p.get("_resolved_personio_project", p["personio_project"])
            if res not in order:
                order.append(res)
            splits[res] = p.get("time_split", 0)

        # Count what already reaches the 8h daily target, keyed by *resolved*
        # project names (the DOM reports resolved names, not config names).
        existing_counts = {res: 0 for res in order}
        for ds in states:
            if ds.hours >= 8.0 and ds.project in existing_counts:
                existing_counts[ds.project] += 1

        total_expected = sum(existing_counts.values()) + len(editable_missing)
        target_counts = allocate_targets(total_expected, splits)

        allocation: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        filled = 0
        failed = 0
        counts = dict(existing_counts)
        filled_projects: dict[str, str] = {}

        for ds in editable_missing:
            res = next_project(counts, target_counts, order)
            allocation.append(
                {"date": ds.date, "displayed": ds.displayed, "project": res}
            )
            if dry_run:
                continue
            filled_projects[ds.date.isoformat()] = res
            try:
                ok = self.fill_time_entry(ds.date, res, existing_hours=ds.hours)
            except BarrierHit:
                raise
            except Exception as e:
                failed += 1
                results.append(
                    {
                        "date": ds.displayed,
                        "project": res,
                        "status": "error",
                        "error": str(e),
                    }
                )
                continue
            if ok:
                filled += 1
                results.append(
                    {"date": ds.displayed, "project": res, "status": "filled"}
                )
            else:
                failed += 1
                results.append(
                    {"date": ds.displayed, "project": res, "status": "failed"}
                )

        final_counts = {res: 0 for res in order}
        if not dry_run:
            # Days beyond end_date (displayed) may legitimately stay unfilled.
            # Stored as attr dates: the barrier check matches on grid keys.
            allowed_missing = [
                ds.date.isoformat()
                for ds in states
                if ds.is_missing and end_date is not None and ds.displayed > end_date
            ]
            # Fills may have navigated elsewhere (e.g. a cross-month day);
            # re-establish this month's view before re-parsing it.
            self.ensure_month_view(month_start)
            self._gate("verify_month", month=month_key, allowed_missing=allowed_missing)
            final_states = self._parse_grid_states()
            for ds in final_states:
                # Attribute a filled day to the project this run assigned it
                # (a day's first read entry may be a pre-existing one).
                proj = filled_projects.get(ds.date.isoformat(), ds.project)
                if ds.hours >= 8.0 and proj in final_counts:
                    final_counts[proj] += 1

            still_missing = [
                ds.displayed.isoformat()
                for ds in final_states
                if ds.is_missing and (end_date is None or ds.displayed <= end_date)
            ]
            drift: list[str] = []
            if still_missing:
                drift.append(f"still missing: {sorted(still_missing)}")
            # Expect existing entries plus what this run planned to add.
            # Comparing against target_counts alone is wrong when an existing
            # entry already exceeds its (rounded) target.
            expected = dict(existing_counts)
            for a in allocation:
                expected[a["project"]] = expected.get(a["project"], 0) + 1
            for res in order:
                if final_counts.get(res, 0) != expected.get(res, 0):
                    drift.append(
                        f"{res}: expected {expected.get(res, 0)}, "
                        f"got {final_counts.get(res, 0)}"
                    )
            if drift:
                errors = [
                    f"{r['date']} {r['project']}: {r['error']}"
                    for r in results
                    if r["status"] == "error"
                ]
                if errors:
                    drift.append("fill errors: " + " | ".join(errors))
                raise DriftError(f"{month_key}: " + "; ".join(drift))
            self._record("verify_month", self._capture(), month=month_key)

        return {
            "month": month_key,
            "missing_days": len(editable_missing),
            "existing_counts": existing_counts,
            "target_counts": target_counts,
            "final_counts": final_counts,
            "allocation": allocation,
            "results": results,
            "filled": filled,
            "failed": failed,
        }


def get_date_range() -> tuple[date, date]:
    today = date.today()
    first_day_this_month = today.replace(day=1)

    if first_day_this_month.month == 1:
        last_month = first_day_this_month.replace(
            year=first_day_this_month.year - 1, month=12
        )
    else:
        last_month = first_day_this_month.replace(month=first_day_this_month.month - 1)

    return last_month, today


def month_range(month: str, today: date | None = None) -> tuple[date, date]:
    """Parse 'YYYY-MM' into a backfill range (first_day, end_day).

    The end is clamped to today so no future day is ever backfilled; a month
    entirely after today is an error. Raises ValueError on a bad string.
    """
    today = today or date.today()
    try:
        first = datetime.strptime(month, "%Y-%m").date().replace(day=1)
    except ValueError:
        raise ValueError(f"invalid month {month!r}, expected YYYY-MM")
    if first > today:
        raise ValueError(f"month {month!r} is in the future")
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(
        days=1
    )
    return first, min(last, today)


def run_backfill(
    page: Page,
    tenant: str,
    employee_id: int,
    projects: list[dict[str, Any]],
    dry_run: bool = False,
    date_range: tuple[date, date] | None = None,
    recorder: StepRecorder | None = None,
    stop_before: str | None = None,
    barrier_dir: str | Path | None = None,
) -> dict[str, Any]:
    if not projects:
        raise ValueError("No projects configured in config.yaml")

    total_split = sum(p.get("time_split", 0) for p in projects)
    if total_split != 100:
        raise ValueError(f"time_split must add up to 100%, got {total_split}%")

    for p in projects:
        if "time_split" not in p:
            raise ValueError("Project missing 'time_split'")
        if "personio_project" not in p:
            raise ValueError("Project missing 'personio_project'")

    state = load_project_state()
    state_projects_list = state.get("projects", [])

    project_names = [proj["name"] for proj in state_projects_list]

    def is_selectable(project_name: str) -> bool:
        for proj in state_projects_list:
            if proj["name"] == project_name:
                return not proj.get("has_children", False)
        return False

    for p in projects:
        config_name = p["personio_project"]

        found = None
        for proj in state_projects_list:
            if proj["name"] == config_name:
                found = proj
                break

        if found:
            if not is_selectable(config_name):
                raise ValueError(
                    f"Project '{config_name}' is a parent project, not a selectable leaf. "
                    f"Please specify a leaf or sub-project."
                )
            p["_resolved_personio_project"] = config_name
        else:
            matches = _fuzzy_match(config_name, project_names)
            if len(matches) == 0:
                if state_projects_list:
                    raise ValueError(
                        f"Personio project '{config_name}' not found in state file. "
                        f"Run 'personio refresh-projects' to update. "
                        f"Available: {project_names}"
                    )
                p["_resolved_personio_project"] = config_name
            elif len(matches) > 1:
                raise ValueError(
                    f"Personio project '{config_name}' is ambiguous. Possible matches: {matches}"
                )
            else:
                match = matches[0]
                if not is_selectable(match):
                    raise ValueError(
                        f"Project '{match}' (matched from '{config_name}') is a parent project, "
                        f"not a selectable leaf. Please specify a leaf or sub-project."
                    )
                p["_resolved_personio_project"] = match

    client = PersonioClient(
        page,
        tenant,
        employee_id,
        recorder=recorder,
        stop_before=stop_before,
        barrier_dir=barrier_dir,
        day_offset=LIVE_DAY_OFFSET,
    )

    start_date, end_date = date_range if date_range is not None else get_date_range()

    total_filled = 0
    total_failed = 0
    all_results = []
    month_summaries = []
    allocation = []

    current = start_date
    while current <= end_date:
        month_start = current.replace(day=1)

        try:
            summary = client.backfill_month(
                month_start, projects, end_date=end_date, dry_run=dry_run
            )
        except BarrierHit:
            raise
        except DriftError:
            raise
        except Exception as e:
            raise ValueError(f"Error backfilling month {month_start}: {e}")

        month_summaries.append(
            {
                "month": summary["month"],
                "missing_days": summary["missing_days"],
                "existing_counts": summary["existing_counts"],
                "target_counts": summary["target_counts"],
                "final_counts": summary["final_counts"],
            }
        )
        all_results.extend(summary["results"])
        allocation.extend(summary["allocation"])
        total_filled += summary["filled"]
        total_failed += summary["failed"]

        if current.month == 12:
            current = current.replace(year=current.year + 1, month=1, day=1)
        else:
            current = current.replace(month=current.month + 1, day=1)

        if current > end_date:
            break

    allocation.sort(key=lambda x: x["date"])

    total_missing = sum(summary["missing_days"] for summary in month_summaries)

    if dry_run:
        return {
            "days_found": total_missing,
            "days_filled": 0,
            "days_failed": 0,
            "dry_run": True,
            "month_summaries": month_summaries,
            "allocation": allocation,
        }

    return {
        "days_found": total_missing,
        "days_filled": total_filled,
        "days_failed": total_failed,
        "results": all_results,
        "month_summaries": month_summaries,
        "allocation": allocation,
    }
