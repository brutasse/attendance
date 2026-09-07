"""Structured, serializable snapshots of the Personio attendance DOM.

A `PageState` is the unit of incremental DOM capture: after every action the
bot takes on the page, `capture_page_state` re-reads the relevant DOM and
returns a structured, JSON-serializable view of it. The `StepRecorder`
persists one `PageState` per interaction step (plus an optional raw HTML
snapshot) so each action can later be verified against the DOM state it
produced.
"""

import json
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import Page

from .parser import (
    is_missing_day,
    parse_hours_from_text,
    parse_project_from_combobox_text,
)

GRID_SELECTORS = [
    "[class*=AttendanceTimeCardsLayout-module__grid]",
    "[class*=AttendanceTimeGrid]",
    "[class*=AttendanceGrid]",
    "div[class*=grid]",
]

SELECTORS = {
    "grid": GRID_SELECTORS,
    "row": ":scope > div",
    "time": "time[datetime]",
    "save": 'button:has-text("Save")',
    "confirm": 'button:has-text("Confirm entry")',
    "cancel": 'button:has-text("Cancel")',
    "combobox": "[role=combobox]",
    "option": "[role=option]",
    "project_trigger": "text=Select a project",
    "project_picker": '[data-test-id="time-period-row-project-picker-trigger"]',
    "add_work": '[data-test-id="timecard-add-work"]',
    "start_input": [
        "input[data-field='start']",
        "input[aria-label*='start' i]",
        "input[placeholder*='start' i]",
    ],
    "end_input": [
        "input[data-field='end']",
        "input[aria-label*='end' i]",
        "input[placeholder*='end' i]",
    ],
}


class StepFailedError(Exception):
    """An action did not produce the expected DOM state."""

    def __init__(self, step: str, expected: str, state: "PageState"):
        self.step = step
        self.expected = expected
        self.state = state
        super().__init__(
            f"step '{step}' failed: expected {expected}; "
            f"actual state: {state.describe()}"
        )


class BarrierHit(Exception):
    """The run stopped at a barrier: the DOM was captured before this action."""

    def __init__(
        self,
        action: str,
        barrier_dir: Path,
        next_action: str | None,
        done: list[str],
        **meta,
    ):
        self.action = action
        self.barrier_dir = barrier_dir
        self.next_action = next_action
        self.done = done
        self.meta = meta
        super().__init__(
            f"barrier: stopped before {action!r}; capture at {barrier_dir}"
        )


def write_barrier_capture(
    out_dir,
    page: Page,
    state: "PageState",
    action: str,
    next_action: str | None,
    done: list[str],
    **meta,
) -> dict[str, Any]:
    """Persist the DOM capture at a barrier: frozen HTML, structured state,
    and the barrier pointer (stop / next / done)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    html = strip_scripts(frozen_page_html(page))
    (out / "capture.html").write_text(html, encoding="utf-8")
    (out / "state.json").write_text(
        json.dumps(state.as_dict(), indent=2), encoding="utf-8"
    )
    barrier = {"stop": action, "meta": meta, "next": next_action, "done": done}
    (out / "barrier.json").write_text(json.dumps(barrier, indent=2), encoding="utf-8")
    return barrier


@dataclass
class DayCell:
    date: str  # ISO YYYY-MM-DD, from <time datetime>
    hours: float
    cursor: str
    is_missing: bool
    project: str | None = None
    text: str = ""


@dataclass
class PanelState:
    is_open: bool
    day: str | None = None
    focused_field: str | None = None
    focused_value: str | None = None
    start: str | None = None
    end: str | None = None
    project: str | None = None
    options: list[dict[str, Any]] = field(default_factory=list)
    options_visible: bool = False
    confirm_visible: bool = False
    starts: list[str | None] = field(default_factory=list)
    ends: list[str | None] = field(default_factory=list)
    combo_texts: list[str] = field(default_factory=list)


@dataclass
class PageState:
    url: str
    days: dict[str, DayCell] = field(default_factory=dict)
    panel: PanelState | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def describe(self) -> str:
        days = ", ".join(
            f"{d.isoformat()}:{c.hours:g}h{'(missing)' if c.is_missing else ''}"
            for d, c in sorted(
                (
                    _parse_iso(k),
                    v,
                )
                for k, v in self.days.items()
            )
        )
        panel = "closed"
        if self.panel is not None:
            panel = (
                f"open(start={self.panel.start!r}, end={self.panel.end!r}, "
                f"project={self.panel.project!r}, "
                f"focused={self.panel.focused_field}={self.panel.focused_value!r}, "
                f"options={len(self.panel.options)})"
            )
        return f"days=[{days}] panel={panel}"


def _parse_iso(value: str) -> date:
    y, m, d = value.split("-")
    return date(int(y), int(m), int(d))


_PANEL_JS = """
([grid, saveEl, confirmEl, cfg]) => {
    const visible = (el) => {
        if (!el) return false;
        if (el.hasAttribute('data-frozen-visible'))
            return el.getAttribute('data-frozen-visible') === '1';
        const style = window.getComputedStyle(el);
        if (style.visibility === 'hidden' || style.display === 'none') return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const out = {
        save_visible: visible(saveEl),
        confirm_visible: visible(confirmEl),
        combos: [],
        start: null,
        end: null,
        options: [],
        options_visible: false,
        active: null,
        panel_day: null,
    };
    for (const cb of document.querySelectorAll(cfg.comboSel)) {
        if (visible(cb))
            out.combos.push(
                (cb.getAttribute('data-frozen-text') || cb.innerText).trim()
            );
    }
    const firstValue = (sels) => {
        for (const sel of sels) {
            for (const el of document.querySelectorAll(sel)) {
                if (visible(el) && 'value' in el) return el.value;
            }
        }
        return null;
    };
    // The live app keeps the period times in hidden input[type=time]
    // elements grouped by data-test-id; the visible editors are
    // contenteditable spans. Read the hidden inputs directly.
    const groupValue = (suffix) => {
        const g = document.querySelector('div[data-test-id$="' + suffix + '"]');
        if (!g) return null;
        const inp = g.querySelector('input[type=time]');
        return inp ? inp.value : null;
    };
    out.start = groupValue('.start') ?? firstValue(cfg.startSels);
    out.end = groupValue('.end') ?? firstValue(cfg.endSels);
    // Every period row's time, in DOM order (live page); the emulated page
    // has no period groups, so fall back to the single captured value.
    const allPeriodValues = (suffix) => {
        const vals = [];
        for (const g of document.querySelectorAll('div[data-test-id$="' + suffix + '"]')) {
            const inp = g.querySelector('input[type=time]');
            vals.push(inp ? inp.value : null);
        }
        return vals;
    };
    out.starts = allPeriodValues('.start');
    out.ends = allPeriodValues('.end');
    if (!out.starts.length) out.starts = out.start ? [out.start] : [];
    if (!out.ends.length) out.ends = out.end ? [out.end] : [];
    for (const opt of document.querySelectorAll(cfg.optionSel)) {
        if (visible(opt)) {
            out.options.push({
                text: (opt.getAttribute('data-frozen-text') || opt.innerText
                    || '').trim(),
                svg: opt.querySelectorAll('svg').length,
            });
        }
    }
    out.options_visible = out.options.length > 0;
    const a = document.activeElement;
    if (a) {
        out.active = {
            tag: a.tagName,
            value: typeof a.value === 'string' ? a.value : null,
            field: a.getAttribute ? a.getAttribute('data-field') : null,
            aria: a.getAttribute ? a.getAttribute('aria-label') : null,
        };
    }
    for (const t of document.querySelectorAll('time[datetime]')) {
        if (grid && grid.contains(t)) continue;
        const v = t.getAttribute('datetime');
        if (v) { out.panel_day = v; break; }
    }
    return out;
}
"""


def _read_panel(page: Page, grid_el) -> dict[str, Any]:
    """Read the edit-panel state in a single round-trip.

    The Save/Confirm buttons are resolved here with Playwright selectors
    (``:has-text`` is not valid in document.querySelector) and passed to the
    page as element handles.
    """
    try:
        save_btn = page.query_selector(SELECTORS["save"])
        confirm_btn = page.query_selector(SELECTORS["confirm"])
        return page.evaluate(
            _PANEL_JS,
            [
                grid_el,
                save_btn,
                confirm_btn,
                {
                    "comboSel": SELECTORS["combobox"],
                    "optionSel": SELECTORS["option"],
                    "startSels": SELECTORS["start_input"],
                    "endSels": SELECTORS["end_input"],
                },
            ],
        )
    except Exception:
        return {}


def _grid_element(page: Page):
    for sel in GRID_SELECTORS:
        el = page.query_selector(sel)
        if el is not None:
            try:
                if el.is_visible():
                    return el
            except Exception:
                return el
    return None


def _read_grid_rows(grid_el) -> list[dict[str, Any]]:
    """Read every grid row (datetime, text, cursor) in a single round-trip."""
    try:
        return grid_el.evaluate(
            """grid => Array.from(grid.children).map(row => {
                const t = row.querySelector('time[datetime]');
                if (!t) return null;
                return {
                    datetime: t.getAttribute('datetime'),
                    text: row.getAttribute('data-frozen-text') || row.innerText,
                    cursor: row.getAttribute('data-cursor')
                        || window.getComputedStyle(row).cursor,
                };
            }).filter(Boolean)"""
        )
    except Exception:
        return []


def capture_page_state(page: Page) -> PageState:
    """Read the current attendance DOM into a structured PageState."""
    error = None
    if "/login" in page.url:
        error = "redirected to login"

    days: dict[str, DayCell] = {}
    grid_el = _grid_element(page)
    if grid_el is not None:
        for item in _read_grid_rows(grid_el):
            iso = item.get("datetime")
            text = item.get("text") or ""
            if not iso or "/8h" not in text:
                continue
            try:
                hours = parse_hours_from_text(text)
            except ValueError:
                continue
            cursor = item.get("cursor") or "unknown"
            days[iso] = DayCell(
                date=iso,
                hours=hours,
                cursor=cursor,
                is_missing=is_missing_day(cursor, text),
                text=text,
            )

    panel = None
    info = _read_panel(page, grid_el)
    combo_texts = info.get("combos", [])
    if (
        info.get("save_visible")
        or info.get("confirm_visible")
        or (grid_el is not None and combo_texts)
    ):
        project = None
        for text in combo_texts:
            parsed = parse_project_from_combobox_text(text)
            if parsed:
                project = parsed
                break

        start = info.get("start")
        end = info.get("end")
        active = info.get("active")
        focused_field = active.get("field") if active else None
        focused_value = active.get("value") if active else None
        if (start is None or end is None) and active and active.get("tag") == "INPUT":
            aria = (active.get("aria") or "").lower()
            if "start" in aria:
                if start is None:
                    start = active.get("value")
                focused_field = focused_field or "start"
            elif "end" in aria:
                if end is None:
                    end = active.get("value")
                focused_field = focused_field or "end"

        panel = PanelState(
            is_open=True,
            day=info.get("panel_day"),
            focused_field=focused_field,
            focused_value=focused_value,
            start=start,
            end=end,
            project=project,
            options=info.get("options") or [],
            options_visible=info.get("options_visible", False),
            confirm_visible=info.get("confirm_visible", False),
            starts=info.get("starts") or [],
            ends=info.get("ends") or [],
            combo_texts=info.get("combos") or [],
        )

    return PageState(url=page.url, days=days, panel=panel, error=error)


def wait_for(
    page: Page,
    predicate: Callable[["PageState"], bool],
    timeout_ms: int = 8000,
    interval_ms: int = 120,
) -> PageState:
    """Poll capture_page_state until predicate holds or timeout.

    Returns the first matching state. Raises StepFailedError on timeout with
    the last observed state, so callers fail loudly with the actual DOM.
    """
    deadline = time.monotonic() + timeout_ms / 1000.0
    state = capture_page_state(page)
    while not predicate(state):
        if time.monotonic() >= deadline:
            raise StepFailedError("wait", "predicate to hold", state)
        page.wait_for_timeout(interval_ms)
        state = capture_page_state(page)
    return state


def strip_scripts(html: str) -> str:
    """Remove <script> blocks so a snapshot is a frozen DOM, not a live page."""
    return re.sub(
        r"<script\b[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE
    )


def frozen_page_html(page: Page) -> str:
    """Serialize the page as a frozen DOM.

    Input values, grid-row cursors, and visibility are baked into attributes
    and the DOM is serialized, all in one atomic evaluate, then the baked
    attributes are removed so the live page keeps working. Personio loads all
    CSS from external CDN stylesheets, so a script-stripped snapshot replayed
    via set_content has no cursor and no layout; the state readers prefer
    these attributes when present.
    """
    save_btn = page.query_selector(SELECTORS["save"])
    confirm_btn = page.query_selector(SELECTORS["confirm"])
    cancel_btn = page.query_selector(SELECTORS["cancel"])
    try:
        return page.evaluate(
            """([saveEl, confirmEl, cancelEl, cfg]) => {
                const removed = [];
                const setAttr = (el, name, value) => {
                    if (!el) return;
                    const prev = el.hasAttribute(name) ? el.getAttribute(name) : null;
                    el.setAttribute(name, value);
                    removed.push([el, name, prev]);
                };
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.visibility === 'hidden' || style.display === 'none')
                        return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const markVis = (el) =>
                    setAttr(el, 'data-frozen-visible', visible(el) ? '1' : '0');
                const markText = (el) =>
                    setAttr(el, 'data-frozen-text', el.innerText);
                for (const el of document.querySelectorAll('input, textarea')) {
                    if ('value' in el) setAttr(el, 'value', el.value);
                }
                for (const el of document.querySelectorAll(
                        '[role=combobox], [role=option]')) {
                    markVis(el);
                    markText(el);
                }
                for (const el of document.querySelectorAll('input, textarea')) {
                    const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                    const ph = (el.getAttribute('placeholder') || '').toLowerCase();
                    const df = el.getAttribute('data-field') || '';
                    if (df === 'start' || df === 'end' || aria.includes('start')
                            || aria.includes('end') || ph.includes('start')
                            || ph.includes('end')) markVis(el);
                }
                for (const sel of cfg.gridSels) {
                    const grid = document.querySelector(sel);
                    if (!grid) continue;
                    for (const row of grid.children) {
                        if (row.querySelector('time[datetime]')) {
                            setAttr(row, 'data-cursor',
                                    window.getComputedStyle(row).cursor);
                            markText(row);
                        }
                    }
                    break;
                }
                for (const el of [saveEl, confirmEl, cancelEl]) markVis(el);
                const html = '<!DOCTYPE html>\\n'
                    + document.documentElement.outerHTML;
                for (const [el, name, prev] of removed) {
                    if (prev === null) el.removeAttribute(name);
                    else el.setAttribute(name, prev);
                }
                return html;
            }""",
            [save_btn, confirm_btn, cancel_btn, {"gridSels": GRID_SELECTORS}],
        )
    except Exception as e:
        import sys

        print(f"DEBUG frozen_page_html: {e!r}", file=sys.stderr)
        return ""


class StepRecorder:
    """Record one PageState (and optionally raw HTML) per interaction step."""

    def __init__(self, out_dir, capture_raw: bool = True):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.capture_raw = capture_raw
        self._seq = 0
        self._fh = open(self.out_dir / "steps.jsonl", "w", encoding="utf-8")
        for stale in self.out_dir.glob("step_*.html"):
            stale.unlink()

    def record(self, step: str, page: Page, state: PageState, **meta) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "seq": self._seq,
            "step": step,
            "meta": meta,
            "state": state.as_dict(),
        }
        if self.capture_raw:
            html = strip_scripts(frozen_page_html(page))
            fname = f"step_{self._seq:03d}_{step}.html"
            (self.out_dir / fname).write_text(html, encoding="utf-8")
            entry["html_file"] = fname
        self._fh.write(json.dumps(entry) + "\n")
        self._fh.flush()
        self._seq += 1
        return entry

    def read_steps(self) -> list[dict[str, Any]]:
        with open(self.out_dir / "steps.jsonl", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def close(self) -> None:
        self._fh.close()
