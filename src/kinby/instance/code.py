"""Read what an instance's instance code declares in its pyproject.toml, and the environment its
scripts and authored tools run in, which every process kinby starts shares the rule of."""

import os
import re
import tomllib
from collections.abc import Collection
from pathlib import Path
from typing import TypedDict

from pydantic import TypeAdapter, ValidationError

from kinby.contracts import CONTROL_TOKEN_VARIABLE
from kinby.instance.layout import (
    CODE_DIR,
    CODE_PROJECT_NAME,
    CODE_TOOLS_DIR,
    CODE_VENV_DIR,
)

#: Names a variable, or a key of a credential file, that holds a secret.
SECRET_NAME = re.compile("KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)


class _KinbyTable(TypedDict, total=False):
    secrets: list[str]
    tools: list[str]


class _ToolTable(TypedDict, total=False):
    kinby: _KinbyTable


class _ProjectTable(TypedDict, total=False):
    dependencies: list[str]


class _Project(TypedDict, total=False):
    project: _ProjectTable
    tool: _ToolTable


_PROJECT = TypeAdapter(_Project)


def declared_secrets(instance_path: Path) -> tuple[str, ...]:
    """The variables the instance code lists under `secrets` in its `[tool.kinby]` table.
    Empty while it has no project."""
    return tuple(_kinby_table(instance_path).get("secrets", []))


def exposed_tools(instance_path: Path) -> tuple[str, ...]:
    """The authored tools the instance code lists under `tools` in its `[tool.kinby]` table.
    Empty while it has no project."""
    return tuple(_kinby_table(instance_path).get("tools", []))


def packages(instance_path: Path) -> tuple[str, ...]:
    """The packages the instance code depends on, as its `[project]` table lists them. Empty
    while it has no project."""
    return tuple(_project(instance_path).get("project", {}).get("dependencies", []))


def authored_tool_module(name: str) -> str:
    """The module of the authored tool *name*, by its path in the instance."""
    return f"{CODE_DIR}/{CODE_TOOLS_DIR}/{name}.py"


def code_python(instance_path: Path) -> Path:
    """The Python of the instance code's venv."""
    return instance_path / CODE_DIR / CODE_VENV_DIR / "bin" / "python"


def script_environment(instance_path: Path) -> dict[str, str]:
    """The environment of a process the instance code runs: the secrets it declares pass."""
    return child_environment(declared_secrets(instance_path))


def child_environment(passed: Collection[str] = ()) -> dict[str, str]:
    """The container's environment for a process kinby starts: without the control token, which
    never leaves the kinby process, and without each variable named like a secret but *passed*
    (ADR 0139)."""
    return {
        name: value
        for name, value in os.environ.items()
        if name != CONTROL_TOKEN_VARIABLE and (name in passed or SECRET_NAME.search(name) is None)
    }


def _kinby_table(instance_path: Path) -> _KinbyTable:
    return _project(instance_path).get("tool", {}).get("kinby", {})


def _project(instance_path: Path) -> _Project:
    path = instance_path / CODE_DIR / CODE_PROJECT_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        return _PROJECT.validate_python(tomllib.loads(text))
    except (tomllib.TOMLDecodeError, ValidationError) as exc:
        raise ValueError(
            f"{CODE_DIR}/{CODE_PROJECT_NAME} must be TOML whose [project] dependencies and "
            f"[tool.kinby] secrets and tools are lists of names: {exc}"
        ) from exc
