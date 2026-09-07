"""Pure functions for parsing Personio DOM elements."""

import re
from datetime import date


def parse_hours_from_text(text: str) -> float:
    """Parse hours from text like '0h/8h' or '8h/8h'."""
    match = re.search(r"(\d+)h/(\d+)h", text)
    if not match:
        raise ValueError(f"Could not parse hours from text: {text}")
    return float(match.group(1))


def extract_date_from_time_element(datetime_attr: str) -> date:
    """Extract the calendar date from <time datetime="YYYY-MM-DD">.

    The datetime attribute is the canonical day identifier: row targeting in
    `fill_time_entry` matches rows by this same raw value, so it must not be
    shifted. A previous +1-day "timezone" adjustment made parsed dates disagree
    with the rows they describe, causing fills to land on the wrong day.
    """
    day_parts = datetime_attr.split("-")
    return date(int(day_parts[0]), int(day_parts[1]), int(day_parts[2]))


def is_missing_day(cursor: str, text: str) -> bool:
    """True if the day needs a bot entry: editable and under the 8h target.

    Covers both empty (0h/8h) and partially filled (e.g. 2h/8h) days; the bot
    adds a full 8h entry to any such day that lacks the 8h/08:00-16:00 entry.
    A day at or above 8h is considered satisfied and left alone.
    """
    if cursor != "pointer":
        return False
    return parse_hours_from_text(text) < 8.0


def parse_project_from_combobox_text(text: str) -> str:
    """Extract project name from combobox text, excluding non-project labels."""
    exclude = ("Work", "Break", "", "Select a project")
    if text.strip() in exclude:
        return ""
    return text.strip()


def parse_day_from_row_text(row_text: str) -> int:
    """Parse day number from row text."""
    for day in range(31, 0, -1):  # Check higher days first
        patterns = [
            f"\n{day} ",
            f"\n{day}",
            f" {day} ",
            f" {day}",
            f"{day} ",  # no leading space
            f"{day}",  # no leading/trailing space
        ]
        for pattern in patterns:
            if pattern in row_text:
                return day
    raise ValueError(f"Could not parse day from row text: {row_text}")


def find_project_in_options(
    options: list[str], config_projects: list[str]
) -> str | None:
    """Find a matching project from dropdown options."""
    for option_text in options:
        for config_proj in config_projects:
            if config_proj.lower() in option_text.lower():
                return config_proj
    return None
