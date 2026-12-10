"""The protected paths of a workspace: those that control git, CI or agent execution (ADR 0139)."""

import os
from pathlib import Path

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


def is_protected(path: str, workspace: Path) -> bool:
    """Whether *path*, taken against *workspace*, is or lies under a protected path, as written
    or once its links resolve."""
    root = workspace.resolve()
    for candidate in (Path(os.path.normpath(root / path)), (root / path).resolve()):
        if candidate.is_relative_to(root) and any(
            candidate.relative_to(root).is_relative_to(protected) for protected in PROTECTED_PATHS
        ):
            return True
    return False
