"""The protected paths of a workspace: those that control git, CI or agent execution (ADR 0139)."""

import os
import posixpath
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path, PurePath, PurePosixPath

from kinby.core.errors import CoreError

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
#: Maximum link hops followed inside a branch's tree before stopping on a loop.
_MAX_LINK_HOPS = 40


class ProtectedPathsError(CoreError):
    """Git could not inspect a branch's commits or tree for protected paths."""


def is_protected(path: str, workspace: Path) -> bool:
    """Whether *path*, taken against *workspace*, is or lies under a protected path, as written
    or once its links resolve. A path written through a link to the workspace, or to the target
    of a protected path that is itself a link, counts too."""
    resolved_workspace = workspace.resolve()
    roots = (Path(os.path.normpath(workspace.absolute())), resolved_workspace)
    lexical = Path(os.path.normpath(workspace.absolute() / path))
    resolved = (workspace / path).resolve()
    if any(
        candidate.is_relative_to(root) and _under_a_protected_path(candidate.relative_to(root))
        for candidate in (lexical, resolved)
        for root in roots
    ):
        return True
    return any(
        resolved.is_relative_to((resolved_workspace / protected).resolve())
        for protected in PROTECTED_PATHS
    )


def changed_protected_paths(checkout: Path, branch: str, past: Sequence[str]) -> list[str]:
    """The paths the commits of *branch* past the ``^ref`` exclusions *past* change that are
    protected or, through links *branch* holds, point at one. Git runs in *checkout*, a checkout
    of the repository.

    A rename counts by both its names, and a merge by what it changes beyond its parents. Links
    count by the targets *branch* commits for them, whatever the checkout holds.
    """
    log = ("log", "-z", "--format=", "--name-only", "--no-renames", "--cc", branch, *past)
    changed = {name for name in _git(checkout, *log).split("\0") if name}
    if not changed:
        return []
    link_blobs: dict[str, str] = {}
    for entry in _git(checkout, "ls-tree", "-r", "-z", branch).split("\0"):
        listed, _, name = entry.partition("\t")
        if listed.startswith(f"{_LINK} "):
            link_blobs[name] = listed.split()[2]
    targets: dict[str, str] = {}

    def link_target(path: str) -> str | None:
        blob = link_blobs.get(path)
        if blob is None:
            return None
        if path not in targets:
            targets[path] = _git(checkout, "cat-file", "blob", blob)
        return targets[path]

    protected_in_tree = tuple(
        PurePosixPath(_resolve_in_tree(protected, link_target)) for protected in PROTECTED_PATHS
    )
    found: list[str] = []
    for name in sorted(changed):
        if is_protected(name, checkout):
            found.append(name)
            continue
        target = _resolve_in_tree(name, link_target)
        if _under_any(PurePosixPath(target), protected_in_tree) or (
            target != name and is_protected(target, checkout)
        ):
            found.append(name)
    return found


def _under_a_protected_path(relative: PurePath) -> bool:
    return any(relative.is_relative_to(protected) for protected in PROTECTED_PATHS)


def _under_any(path: PurePosixPath, roots: Sequence[PurePosixPath]) -> bool:
    return any(
        path.is_relative_to(root)
        and (root != PurePosixPath(".") or not path.parts or path.parts[0] != "..")
        for root in roots
    )


def _resolve_in_tree(path: str, link_target: Callable[[str], str | None]) -> str:
    """Resolve *path* through committed links in a branch's tree.

    Stops once the path escapes the tree (an absolute path or a leading ``..``) or after
    ``_MAX_LINK_HOPS`` links, returning the normalised path reached so far.
    """
    pending = list(PurePosixPath(path).parts)
    resolved: list[str] = []
    hops = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "/":
            return posixpath.normpath(posixpath.join("/", *pending))
        if part == "..":
            if resolved:
                resolved.pop()
                continue
            return posixpath.normpath(posixpath.join("..", *pending))
        resolved.append(part)
        if (target := link_target("/".join(resolved))) is not None:
            hops += 1
            if hops > _MAX_LINK_HOPS:
                return posixpath.normpath(posixpath.join(*resolved, *pending))
            resolved.pop()
            if target.startswith("/"):
                return posixpath.normpath(posixpath.join(target, *pending))
            pending = [*PurePosixPath(target).parts, *pending]
    return "/".join(resolved) or "."


def _git(checkout: Path, *arguments: str) -> str:
    try:
        ran = subprocess.run(
            ("git", *arguments), cwd=checkout, capture_output=True, text=True, check=False
        )
    except OSError as exc:
        raise ProtectedPathsError(f"git {arguments[0]} could not start: {exc}") from exc
    if ran.returncode != 0:
        said = ran.stderr.strip() or ran.stdout.strip() or "no output"
        raise ProtectedPathsError(f"git {arguments[0]} exited with code {ran.returncode}: {said}")
    return ran.stdout
