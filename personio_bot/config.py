import json
import os
from pathlib import Path
from typing import Any

import yaml


class ConfigError(Exception):
    pass


def get_project_state_path() -> Path:
    config_dir = os.environ.get("PERSONIO_CONFIG_DIR")
    if config_dir:
        return Path(config_dir) / "projects_state.json"
    return Path(__file__).parent.parent / "projects_state.json"


def load_project_state() -> dict[str, Any]:
    state_path = get_project_state_path()
    if not state_path.exists():
        return {}
    with open(state_path) as f:
        return json.load(f)


def _fuzzy_match(query: str, choices: list[str]) -> list[str]:
    query_lower = query.lower()
    matches = []

    for choice in choices:
        choice_lower = choice.lower()
        if query_lower in choice_lower:
            matches.append(choice)

    return matches


def _resolve_personio_project(
    config_project_name: str,
    state_projects: dict[str, str | None],
) -> str:
    if not state_projects:
        raise ConfigError(
            f"Personio project '{config_project_name}' specified but no project state found. "
            f"Run 'personio refresh-projects' first."
        )

    if config_project_name in state_projects:
        parent = state_projects[config_project_name]
        if parent is not None:
            raise ConfigError(
                f"Project '{config_project_name}' is a parent project with children. "
                f"Please specify a leaf project."
            )
        return config_project_name

    matches = _fuzzy_match(config_project_name, list(state_projects.keys()))

    if len(matches) == 0:
        raise ConfigError(
            f"Personio project '{config_project_name}' not found in state file. "
            f"Run 'personio refresh-projects' to update. Available: {list(state_projects.keys())}"
        )

    if len(matches) > 1:
        raise ConfigError(
            f"Personio project '{config_project_name}' is ambiguous. "
            f"Possible matches: {matches}"
        )

    match = matches[0]
    parent = state_projects[match]
    if parent is not None:
        raise ConfigError(
            f"Project '{match}' (matched from '{config_project_name}') is a parent project with children. "
            f"Please specify a leaf project."
        )

    return match


def load_config(config_path: str | None = None) -> dict[str, Any]:
    if config_path is None:
        config_path = os.environ.get("PERSONIO_CONFIG", "config.yaml")

    path = Path(config_path)
    if not path.exists():
        raise ConfigError(f"Config file not found: {config_path}")

    with open(path) as f:
        config = yaml.safe_load(f)

    if not config:
        raise ConfigError("Config file is empty")

    _validate_config(config)

    return config


def _validate_config(config: dict[str, Any]) -> None:
    pass


def get_employee_id(config: dict[str, Any]) -> int:
    return config.get("employee_id")


def get_projects(config: dict[str, Any]) -> list[dict[str, Any]]:
    return config.get("projects", [])
