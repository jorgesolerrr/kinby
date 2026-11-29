"""Record the workspace at a turn boundary in a shadow repository kinby owns."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import NewType, Protocol
from uuid import UUID

from kinby.contracts import ChangeStatus, FileChange, TreeId

logger = logging.getLogger(__name__)

SNAPSHOTS_DIR = "snapshots.git"
_AUTHOR_NAME = "kinby"
_AUTHOR_EMAIL = "kinby@localhost"
_CANCEL_WAIT_SECONDS = 5.0
_KILL_WAIT_SECONDS = 1.0
#: How long to wait for the loop to report git's exit once git has closed its output.
_EXIT_WAIT_SECONDS = 1.0
_INDEX_WRITERS = frozenset({"read-tree", "add", "update-index"})
#: How long one git command may run before the snapshot gives up on it. A snapshot is never worth
#: holding the turn's claim and the scheduler's pass for longer (ADR 0027).
_GIT_SECONDS = 120.0

SnapshotRef = NewType("SnapshotRef", str)


class SnapshotBoundary(StrEnum):
    """Which end of a turn a workspace snapshot records."""

    BEFORE = "before"
    AFTER = "after"


def snapshot_ref(thread_id: UUID, turn_id: UUID, boundary: SnapshotBoundary) -> SnapshotRef:
    """The ref a turn's snapshot lives under, so plain git can list it."""
    return SnapshotRef(f"refs/kinby/snapshots/{thread_id}/{turn_id}/{boundary}")


class SnapshotError(Exception):
    """A git command for a workspace snapshot failed."""


class SnapshotStore(Protocol):
    async def capture(self, ref: SnapshotRef) -> TreeId: ...

    async def diff(self, before: TreeId, after: TreeId) -> WorkspaceDiff: ...

    async def preview_restore(self, tree: TreeId) -> WorkspaceDiff: ...

    async def restore(self, tree: TreeId) -> None: ...


@dataclass(frozen=True)
class WorkspaceDiff:
    files: list[FileChange]
    patch: str


class WorkspaceSnapshots:
    """A bare git repository under ``.state`` with the workspace as its work tree."""

    def __init__(self, git_dir: Path, work_tree: Path) -> None:
        self._git_dir = git_dir
        self._work_tree = work_tree
        # Turns on different threads share one workspace, one index and one lock file,
        # so every command that rebuilds the index waits its turn here.
        self._rebuilding_the_index = asyncio.Lock()

    @staticmethod
    async def open(
        state_dir: Path,
        workspace: Path,
        *,
        enabled: bool,
    ) -> WorkspaceSnapshots | None:
        """Return the store, or ``None`` when snapshots are off or git is absent."""
        if not enabled:
            return None
        if not await _git_is_installed():
            logger.warning("Git is not installed, so kinby records no workspace snapshots.")
            return None
        snapshots = WorkspaceSnapshots(state_dir / SNAPSHOTS_DIR, workspace)
        try:
            await snapshots._create()
        except SnapshotError:
            logger.warning(
                "The workspace snapshot store could not be opened.",
                exc_info=True,
            )
            return None
        return snapshots

    async def capture(self, ref: SnapshotRef) -> TreeId:
        """Stage the whole work tree, commit it, point *ref* at the commit."""
        async with self._rebuilding_the_index:
            await self._stage_work_tree()
            tree = TreeId(await self._git("write-tree"))
            commit = await self._git("commit-tree", tree, "-m", ref)
            await self._git("update-ref", ref, commit)
        return tree

    async def restore(self, tree: TreeId) -> None:
        """Make the work tree match *tree*, leaving ignored files where they are."""
        async with self._rebuilding_the_index:
            target = await self._restorable_tree(tree)
            # read-tree only removes what the index knows, so a file added since the
            # last capture has to be staged first or it would survive the restore.
            await self._stage_work_tree()
            await self._git("read-tree", "--reset", "-u", target)

    async def preview_restore(self, tree: TreeId) -> WorkspaceDiff:
        """Describe the changes that restoring *tree* would make."""
        async with self._rebuilding_the_index:
            target = await self._restorable_tree(tree)
            await self._stage_work_tree()
            current = TreeId(await self._git("write-tree"))
            return await self._diff(current, target)

    async def _restorable_tree(self, tree: TreeId) -> TreeId:
        """Remove paths ignored by the live workspace from a historical tree."""
        paths = await self._git_output("ls-tree", "-r", "--name-only", "-z", tree)
        ignored = await self._git_output(
            "check-ignore",
            "--no-index",
            "--stdin",
            "-z",
            stdin=paths,
            allowed_returncodes=(0, 1),
        )
        if not ignored:
            return tree
        await self._git("read-tree", "--reset", tree)
        await self._git_output(
            "update-index",
            "--force-remove",
            "-z",
            "--stdin",
            stdin=ignored,
        )
        return TreeId(await self._git("write-tree"))

    async def _stage_work_tree(self) -> None:
        # The index outlives a capture, so a file staged before a .gitignore rule
        # matched it would stay staged. Rebuild from the work tree every time.
        await self._git("read-tree", "--empty")
        await self._git("add", "--all")

    async def diff(self, before: TreeId, after: TreeId) -> WorkspaceDiff:
        """Describe the paths and line changes between two workspace snapshots."""
        return await self._diff(before, after)

    async def _diff(self, before: TreeId, after: TreeId) -> WorkspaceDiff:
        statuses = _parse_statuses(
            await self._git("diff", "--name-status", "-z", "-M", before, after)
        )
        counts = _parse_numstat(await self._git("diff", "--numstat", "-z", "-M", before, after))
        files = [
            FileChange(
                path=path,
                status=status,
                additions=counts[path][0],
                deletions=counts[path][1],
            )
            for path, status in statuses
        ]
        patch = await self._git_output("diff", "-p", "-M", before, after)
        return WorkspaceDiff(files, patch)

    async def _create(self) -> None:
        if self._git_dir.is_dir():
            return
        # init.defaultObjectFormat or GIT_DEFAULT_HASH would otherwise decide the
        # hash, and a TreeId is forty hex characters.
        await _run_git(
            "init",
            "--bare",
            "--quiet",
            "--object-format=sha1",
            str(self._git_dir),
            cwd=None,
        )
        # A restored file must come back byte for byte, whatever the platform,
        # and commit-tree needs an identity the user's git config cannot supply.
        for name, value in (
            ("core.autocrlf", "false"),
            ("core.safecrlf", "false"),
            ("user.name", _AUTHOR_NAME),
            ("user.email", _AUTHOR_EMAIL),
        ):
            await _run_git(f"--git-dir={self._git_dir}", "config", name, value, cwd=None)

    async def _git(self, *arguments: str) -> str:
        return (await self._git_output(*arguments)).strip()

    async def _git_output(
        self,
        *arguments: str,
        stdin: str | None = None,
        allowed_returncodes: tuple[int, ...] = (0,),
    ) -> str:
        # Only these take index.lock, and they run under _rebuilding_the_index, so a lock left by
        # one that was killed belongs to nobody else.
        writes_the_index = arguments[0] in _INDEX_WRITERS
        return await _run_git_output(
            f"--git-dir={self._git_dir}",
            f"--work-tree={self._work_tree}",
            *arguments,
            cwd=self._work_tree,
            stdin=stdin,
            allowed_returncodes=allowed_returncodes,
            index_lock=self._git_dir / "index.lock" if writes_the_index else None,
        )


async def _git_is_installed() -> bool:
    try:
        await _run_git("--version", cwd=None)
    except SnapshotError:
        return False
    return True


async def _run_git(*arguments: str, cwd: Path | None) -> str:
    return (await _run_git_output(*arguments, cwd=cwd)).strip()


async def _run_git_output(
    *arguments: str,
    cwd: Path | None,
    stdin: str | None = None,
    allowed_returncodes: tuple[int, ...] = (0,),
    index_lock: Path | None = None,
) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            *arguments,
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise SnapshotError(f"git {_subcommand(arguments)} could not run: {exc}") from exc
    output: tuple[bytes, bytes] | None = None
    returncode: int | None = None
    try:
        async with asyncio.timeout(_GIT_SECONDS):
            output = await _exchange(process, None if stdin is None else stdin.encode())
        # Git closed its output, so it has exited or is about to. A loop that lost track of its
        # pidfd never says so, and the kernel answers instead (#1567).
        returncode = await _exited(process, _EXIT_WAIT_SECONDS)
    except TimeoutError:
        pass
    except asyncio.CancelledError:
        # An interrupt cancels the turn mid-capture. Let git finish and release
        # index.lock, or the capture that closes the turn finds the lock taken.
        # These commands write at most a hex id, so no pipe fills while we wait.
        await _stop(process, _CANCEL_WAIT_SECONDS, index_lock)
        raise
    except OSError as exc:
        raise SnapshotError(f"git {_subcommand(arguments)} could not run: {exc}") from exc
    if output is None or returncode is None:
        await _stop(process, 0, index_lock)
        raise SnapshotError(
            f"git {_subcommand(arguments)} did not finish within {_GIT_SECONDS:g} seconds."
        )
    stdout, stderr = output
    if returncode not in allowed_returncodes:
        reason = stderr.decode(errors="replace").strip()
        raise SnapshotError(f"git {_subcommand(arguments)} failed: {reason}")
    return stdout.decode()


async def _exchange(
    process: asyncio.subprocess.Process, stdin: bytes | None
) -> tuple[bytes, bytes]:
    """Feed git *stdin* while reading all it writes, as ``communicate`` does without the wait."""
    assert process.stdout is not None and process.stderr is not None

    async def feed() -> None:
        if process.stdin is None:
            return
        with suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.write(stdin or b"")
            await process.stdin.drain()
        process.stdin.close()

    stdout, stderr, _ = await asyncio.gather(process.stdout.read(), process.stderr.read(), feed())
    return stdout, stderr


async def _stop(process: asyncio.subprocess.Process, grace: float, index_lock: Path | None) -> None:
    """Give git *grace* seconds to exit, then kill it, never waiting long on the loop to say so.

    A git killed while it held *index_lock* never removes it, which would fail every later
    capture and restore, so the lock goes once the killed git is gone.
    """
    if await _exited(process, grace) is None:
        with suppress(ProcessLookupError):
            process.kill()
        if await _exited(process, _KILL_WAIT_SECONDS) is not None and index_lock is not None:
            index_lock.unlink(missing_ok=True)


async def _exited(process: asyncio.subprocess.Process, seconds: float) -> int | None:
    """The exit code the loop reports within *seconds*, or else the kernel's."""
    with suppress(TimeoutError):
        return await asyncio.wait_for(process.wait(), seconds)
    return _reaped(process)


def _reaped(process: asyncio.subprocess.Process) -> int | None:
    """Reap the child if it has exited and return its code, or ``None`` while it runs."""
    try:
        pid, status = os.waitpid(process.pid, os.WNOHANG)
    except ChildProcessError:
        # The loop reaped it in the meantime.
        return process.returncode
    return None if pid == 0 else os.waitstatus_to_exitcode(status)


def _subcommand(arguments: tuple[str, ...]) -> str:
    """The verb in a git call, past the --git-dir and --work-tree flags it carries."""
    return next((argument for argument in arguments if not argument.startswith("-")), "git")


def _parse_statuses(output: str) -> list[tuple[str, ChangeStatus]]:
    tokens = output.split("\0")
    changes: list[tuple[str, ChangeStatus]] = []
    index = 0
    while index < len(tokens) and tokens[index]:
        code = tokens[index]
        path = tokens[index + 1]
        index += 2
        if code.startswith("R"):
            path = tokens[index]
            index += 1
        changes.append((path, _change_status(code)))
    return changes


def _parse_numstat(output: str) -> dict[str, tuple[int, int]]:
    tokens = output.split("\0")
    counts: dict[str, tuple[int, int]] = {}
    index = 0
    while index < len(tokens) and tokens[index]:
        additions, deletions, path = tokens[index].split("\t", 2)
        index += 1
        if not path:
            index += 1
            path = tokens[index]
            index += 1
        counts[path] = (_line_count(additions), _line_count(deletions))
    return counts


def _change_status(code: str) -> ChangeStatus:
    return {
        "A": ChangeStatus.ADDED,
        "M": ChangeStatus.MODIFIED,
        "D": ChangeStatus.DELETED,
        "R": ChangeStatus.RENAMED,
        "T": ChangeStatus.MODIFIED,
    }[code[0]]


def _line_count(value: str) -> int:
    return 0 if value == "-" else int(value)
