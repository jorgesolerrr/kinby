"""The protected paths of a workspace: those that control git, CI or agent execution (ADR 0139)."""

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path, PurePath

#: Each protected path, relative to the workspace root. What lies under one is protected too.
PROTECTED_PATHS = (
    ".git/hooks",
    ".git/config",
    ".githooks",
    ".claude",
    ".codex",
    ".agents",
    ".gemini",
    ".mcp.json",
    ".github/workflows",
    ".github/hooks",
    ".github/actions",
)
#: The mode git records a link with.
_LINK = "120000"


def is_protected(path: str, workspace: Path) -> bool:
    """Whether *path*, taken against *workspace*, is or lies under a protected path, as written
    or once its links resolve. A path written through a link to the workspace counts too."""
    roots = (Path(os.path.normpath(workspace.absolute())), workspace.resolve())
    candidates = (Path(os.path.normpath(workspace.absolute() / path)), (workspace / path).resolve())
    return any(
        candidate.is_relative_to(root) and _under_a_protected_path(candidate.relative_to(root))
        for candidate in candidates
        for root in roots
    )


def changed_protected_paths(checkout: Path, branch: str, past: Sequence[str]) -> list[str]:
    """The paths the commits of *branch* past the ``^ref`` exclusions *past* change that are
    protected or, as a link *branch* holds, point at one. Git runs in *checkout*, a checkout of
    the repository.

    A rename counts by both its names, and a merge by what it changes beyond its parents. A link
    counts by the target *branch* commits for it, whatever the checkout holds.
    """
    log = ("log", "-z", "--format=", "--name-only", "--no-renames", "--cc", branch, *past)
    changed = {name for name in _git(checkout, *log).split("\0") if name}
    links: dict[str, str] = {}
    for entry in _git(checkout, "ls-tree", "-r", "-z", branch).split("\0"):
        listed, _, name = entry.partition("\t")
        if listed.startswith(f"{_LINK} ") and name in changed:
            links[name] = _git(checkout, "cat-file", "blob", listed.split()[2])
    return sorted(
        name
        for name in changed
        if is_protected(name, checkout)
        or (
            name in links
            and is_protected(os.path.join(os.path.dirname(name), links[name]), checkout)
        )
    )


def _under_a_protected_path(relative: PurePath) -> bool:
    return any(relative.is_relative_to(protected) for protected in PROTECTED_PATHS)


def _git(checkout: Path, *arguments: str) -> str:
    return subprocess.run(
        ("git", *arguments), cwd=checkout, capture_output=True, text=True, check=True
    ).stdout
