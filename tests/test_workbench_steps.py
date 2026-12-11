"""A workbench runs the step the hub sends in the run's folder, which it cuts when it lacks it, and
removes that folder when the hub asks."""

import asyncio
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
from collections.abc import Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic, sleep
from typing import IO
from uuid import UUID, uuid4

import pytest

from kinby.contracts import (
    ClientStepRun,
    CodeStepRun,
    CodingClient,
    CommandStepRun,
    DelegatedRunOutcome,
    FactoryRunOrigin,
    FactoryRunTranscript,
    FactoryRunTranscriptCommand,
    IntakeRunCommand,
    IntakeRunResult,
    ReasoningEffort,
    RunFolder,
    RunFolderRemoveCommand,
    StepEnding,
    StepResult,
    StepRunCommand,
    UsageSource,
)
from kinby.core.errors import IntakeFailed
from kinby.instance.code import SECRET_NAME
from kinby.workbench import WorkbenchSteps, prepare_workspace
from tests.test_hub_factories import write_factory
from tests.test_workbench_workspace import _seed

BRANCH = RunFolder(branch="tickets/issue-12")
PLAIN = RunFolder(branch=None)
LABEL = """\
from kinby.plugins.tools import tool


@tool(write=True)
def label_issue(issue: int) -> dict[str, str]:
    \"\"\"Label the issue.\"\"\"
    return {{"label": "{label} {{}}".format(issue)}}
"""
CHECK = """\
from kinby.plugins.hooks import HookResult, StepEnd, hook


@hook
def drafted(end: StepEnd) -> HookResult:
    drafted = (end.workspace / "draft.md").is_file()
    return HookResult(
        values={"ending": end.ending.value, "drafted": drafted, "issue": end.work_item["issue"]},
        outcome=None if drafted else "redraft",
    )


@hook
def refused(end: StepEnd) -> None:
    raise ValueError("the draft has no title")


@hook
async def silent(end: StepEnd) -> None:
    return None
"""


#: The secrets of the workbench that no factory declares: its control token, and the secret an
#: intake's deliveries are signed with.
UNDECLARED = ("KINBY_CONTROL_TOKEN", "GITHUB_WEBHOOK_SECRET")


def declare_secrets(tmp_path: Path) -> None:
    """Have the tickets factory require a GitHub token, Claude's token and Anthropic's key."""
    folder = tmp_path / "factories" / "tickets"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "factory.yaml").write_text(
        """\
name: tickets
requires:
  secrets:
    - { name: GH_TOKEN, label: GitHub token, description: Pushes., type: text, required: true }
    - name: CLAUDE_CODE_OAUTH_TOKEN
      label: Claude token
      description: Signs Claude in.
      type: text
      required: true
    - { name: ANTHROPIC_API_KEY, label: API key, description: Bills., type: text, required: true }
work_item: { issue: int }
steps:
  - { id: implement, kind: command, run: ["true"] }
""",
        encoding="utf-8",
    )


def _workbench(tmp_path: Path, source: str | None) -> WorkbenchSteps:
    directory = tmp_path / "workbench"
    prepare_workspace(directory / "workspace", source)
    return WorkbenchSteps(directory, tmp_path / "factories", tmp_path / "shipped")


def _command(
    run_id: UUID,
    step: CommandStepRun | CodeStepRun | ClientStepRun,
    folder: RunFolder,
    attempt: int = 1,
    *,
    fresh: bool = False,
    check: str | None = None,
) -> StepRunCommand:
    return StepRunCommand(
        step=step,
        origin=FactoryRunOrigin(factory="tickets", run_id=run_id, step=step.kind),
        attempt=attempt,
        hook=check,
        work_item={"issue": 12},
        folder=folder,
        fresh_folder=fresh,
    )


def _git(directory: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], cwd=directory, capture_output=True, text=True, check=True
    ).stdout.strip()


def _run_folder(tmp_path: Path, run_id: UUID) -> Path:
    """The directory a run works in on a plain workspace."""
    return tmp_path / "workbench" / "runs" / str(run_id)


def test_commands_run_in_a_run_worktree_cut_from_the_clone_on_the_runs_branch(tmp_path):
    workbench = _workbench(tmp_path, str(_seed(tmp_path)))
    run_id = uuid4()
    step = CommandStepRun(run=["touch made", "git status --short"])

    result = asyncio.run(workbench.run(_command(run_id, step, BRANCH)))

    worktree = tmp_path / "workbench" / "worktrees" / "tickets" / "issue-12"
    assert result.ending is StepEnding.CLEAN
    assert (worktree / "made").is_file()
    assert (worktree / "NOTES.md").is_file()
    assert _git(worktree, "branch", "--show-current") == "tickets/issue-12"
    assert not (tmp_path / "workbench" / "workspace" / "made").exists()


def test_a_failed_step_leaves_its_uncommitted_files_for_the_retry_to_find(tmp_path):
    workbench = _workbench(tmp_path, str(_seed(tmp_path)))
    run_id = uuid4()
    draft = CommandStepRun(run=["touch draft.md", "false"])
    found = CommandStepRun(run=["test -f draft.md"])

    failed = asyncio.run(workbench.run(_command(run_id, draft, BRANCH)))
    retried = asyncio.run(workbench.run(_command(run_id, found, BRANCH, attempt=2)))

    assert failed.ending is StepEnding.FAILED
    assert retried.ending is StepEnding.CLEAN


def test_a_fresh_folder_is_a_run_worktree_cut_again_from_the_base(tmp_path):
    workbench = _workbench(tmp_path, str(_seed(tmp_path)))
    run_id = uuid4()
    draft = CommandStepRun(
        run=[
            "touch draft.md",
            "git add draft.md",
            "git -c user.name=kinby -c user.email=kinby@example.com commit --quiet -m draft",
            "git push --quiet origin tickets/issue-12",
            "touch notes.md",
        ]
    )
    drafted = asyncio.run(workbench.run(_command(run_id, draft, BRANCH)))

    again = asyncio.run(
        workbench.run(_command(run_id, CommandStepRun(run=["true"]), BRANCH, 2, fresh=True))
    )

    worktree = tmp_path / "workbench" / "worktrees" / "tickets" / "issue-12"
    workspace = tmp_path / "workbench" / "workspace"
    assert (drafted.ending, again.ending) == (StepEnding.CLEAN, StepEnding.CLEAN)
    assert sorted(path.name for path in worktree.iterdir()) == [".git", "NOTES.md"]
    assert _git(worktree, "rev-parse", "HEAD") == _git(workspace, "rev-parse", "origin/HEAD")
    assert _git(worktree, "branch", "--show-current") == "tickets/issue-12"


def test_a_fresh_folder_is_a_directory_named_for_the_run_emptied_again(tmp_path):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    asyncio.run(workbench.run(_command(run_id, CommandStepRun(run=["touch draft.md"]), PLAIN)))

    asyncio.run(workbench.run(_command(run_id, CommandStepRun(run=["true"]), PLAIN, 2, fresh=True)))

    assert list((tmp_path / "workbench" / "runs" / str(run_id)).iterdir()) == []


def test_removing_a_run_worktree_removes_it_and_its_branch(tmp_path):
    workbench = _workbench(tmp_path, str(_seed(tmp_path)))
    run_id = uuid4()
    asyncio.run(workbench.run(_command(run_id, CommandStepRun(run=["touch made"]), BRANCH)))

    asyncio.run(workbench.remove_folder(RunFolderRemoveCommand(run_id=run_id, folder=BRANCH)))

    workspace = tmp_path / "workbench" / "workspace"
    assert not (tmp_path / "workbench" / "worktrees" / "tickets" / "issue-12").exists()
    assert _git(workspace, "branch", "--list", "tickets/issue-12") == ""


NAMING = """\
import subprocess
from pathlib import Path

from kinby.plugins.tools import tool


@tool(write=False)
def agent_branch(issue: int, workspace: str) -> dict[str, str]:
    \"\"\"Name the issue's branch, stacked on the newest feature branch.\"\"\"
    subprocess.run(["git", "fetch", "--quiet", "origin"], cwd=workspace, check=True)
    (Path(workspace) / "named").write_text(str(issue))
    return {"branch": f"agent/{issue}-dark-mode", "base": "feature"}


@tool(write=False)
def no_branch(issue: int) -> dict[str, str]:
    \"\"\"Name nothing.\"\"\"
    return {"base": "main"}


@tool(write=False)
def blocked(issue: int) -> dict[str, str]:
    \"\"\"Refuse to pick a base.\"\"\"
    raise RuntimeError("No agent branch holds every open blocker's agent branch.")
"""


def _featured(tmp_path: Path) -> Path:
    """The seed, with a branch feature one commit past main."""
    seed = _seed(tmp_path)
    _git(seed, "switch", "--quiet", "-c", "feature")
    (seed / "feature.md").write_text("Stacked.\n", encoding="utf-8")
    _git(seed, "add", "feature.md")
    _git(seed, "-c", "user.name=kinby", "-c", "user.email=kinby@example.com", "commit", "-qm", "f")
    _git(seed, "switch", "--quiet", "main")
    return seed


def test_a_factorys_worktree_call_names_the_run_worktrees_branch_and_the_base_it_is_cut_from(
    tmp_path,
):
    workbench = _workbench(tmp_path, str(_featured(tmp_path)))
    write_factory(tmp_path / "factories" / "tickets", {"tools/branch.py": NAMING})
    run_id = uuid4()
    named = RunFolder(branch=None, named_by="agent_branch")

    first = asyncio.run(workbench.run(_command(run_id, CommandStepRun(run=["touch a"]), named)))
    kept = RunFolder(branch="agent/12-dark-mode", base="feature")
    second = asyncio.run(
        workbench.run(_command(run_id, CommandStepRun(run=["test -f a"]), kept, 2))
    )

    worktree = tmp_path / "workbench" / "worktrees" / "agent" / "12-dark-mode"
    assert first == StepResult(
        ending=StepEnding.CLEAN,
        summary=first.summary,
        values={"branch": "agent/12-dark-mode", "base": "feature"},
    )
    assert second.ending is StepEnding.CLEAN
    assert second.values == {}
    assert (worktree / "feature.md").is_file()
    assert _git(worktree, "branch", "--show-current") == "agent/12-dark-mode"
    assert (tmp_path / "workbench" / "workspace" / "named").read_text() == "12"


def test_a_fresh_folder_is_named_again_and_cut_again_from_the_base(tmp_path):
    workbench = _workbench(tmp_path, str(_featured(tmp_path)))
    write_factory(tmp_path / "factories" / "tickets", {"tools/branch.py": NAMING})
    run_id = uuid4()
    named = RunFolder(branch=None, named_by="agent_branch")
    asyncio.run(workbench.run(_command(run_id, CommandStepRun(run=["touch draft.md"]), named)))

    again = asyncio.run(
        workbench.run(_command(run_id, CommandStepRun(run=["true"]), named, 2, fresh=True))
    )

    worktree = tmp_path / "workbench" / "worktrees" / "agent" / "12-dark-mode"
    assert again.values == {"branch": "agent/12-dark-mode", "base": "feature"}
    assert sorted(path.name for path in worktree.iterdir()) == [".git", "NOTES.md", "feature.md"]


@pytest.mark.parametrize(
    ("call", "summary"),
    [
        ("no_branch", 'Tool "no_branch" named no branch and base for the run worktree.'),
        (
            "blocked",
            'Tool "blocked" failed: RuntimeError: No agent branch holds every open blocker\'s '
            "agent branch.",
        ),
    ],
    ids=["unnamed", "raises"],
)
def test_a_step_whose_folder_is_not_named_fails_before_it_starts(tmp_path, call, summary):
    workbench = _workbench(tmp_path, str(_seed(tmp_path)))
    write_factory(tmp_path / "factories" / "tickets", {"tools/branch.py": NAMING})
    run_id = uuid4()
    step = CommandStepRun(run=["touch started"])

    result = asyncio.run(
        workbench.run(_command(run_id, step, RunFolder(branch=None, named_by=call)))
    )

    assert result == StepResult(ending=StepEnding.FAILED, summary=summary)
    assert not (tmp_path / "workbench" / "worktrees").exists()


PLACES = """\
from kinby.plugins.tools import tool


@tool(write=False)
def places(workspace: str, folder: str) -> dict[str, str]:
    \"\"\"Say where the call runs.\"\"\"
    return {"workspace": workspace, "folder": folder}


@tool(write=False)
def scan_places(workspace: str) -> list[dict[str, str]]:
    \"\"\"Find the workspace as a work item.\"\"\"
    return [{"workspace": workspace}]
"""


def test_a_factorys_tool_takes_the_workspace_and_the_run_folder_by_name(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"tools/places.py": PLACES})
    run_id = uuid4()

    called = asyncio.run(workbench.run(_command(run_id, CodeStepRun(call="places"), PLAIN)))
    found = asyncio.run(workbench.intake(IntakeRunCommand(factory="tickets", call="scan_places")))

    workspace = str(tmp_path / "workbench" / "workspace")
    assert called.values == {
        "workspace": workspace,
        "folder": str(tmp_path / "workbench" / "runs" / str(run_id)),
    }
    assert found == IntakeRunResult(work_items=[{"workspace": workspace}])


def test_removing_a_run_worktree_removes_a_directory_named_for_the_run_beside_it(tmp_path):
    workbench = _workbench(tmp_path, str(_seed(tmp_path)))
    run_id = uuid4()
    asyncio.run(workbench.run(_command(run_id, CommandStepRun(run=["true"]), PLAIN)))
    asyncio.run(workbench.run(_command(run_id, CommandStepRun(run=["true"]), BRANCH)))

    asyncio.run(workbench.remove_folder(RunFolderRemoveCommand(run_id=run_id, folder=BRANCH)))

    assert not (tmp_path / "workbench" / "runs" / str(run_id)).exists()
    assert not (tmp_path / "workbench" / "worktrees" / "tickets" / "issue-12").exists()


def test_on_a_plain_workspace_a_run_works_in_a_directory_named_for_it_until_it_goes(tmp_path):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    draft = CommandStepRun(run=["touch draft.md", "false"])

    failed = asyncio.run(workbench.run(_command(run_id, draft, PLAIN)))
    folder = tmp_path / "workbench" / "runs" / str(run_id)
    kept = (folder / "draft.md").is_file()
    asyncio.run(workbench.remove_folder(RunFolderRemoveCommand(run_id=run_id, folder=PLAIN)))

    assert failed.ending is StepEnding.FAILED
    assert kept
    assert not folder.exists()


def test_a_command_step_runs_each_command_without_a_shell(tmp_path):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    step = CommandStepRun(run=["touch made", "echo $HOME > redirected"])

    result = asyncio.run(workbench.run(_command(run_id, step, PLAIN)))

    assert result.ending is StepEnding.CLEAN
    assert (_run_folder(tmp_path, run_id) / "made").is_file()
    assert not (_run_folder(tmp_path, run_id) / "redirected").exists()


def test_a_command_step_runs_with_the_secrets_its_factory_requires_and_no_other_secret(
    tmp_path, monkeypatch
):
    declare_secrets(tmp_path)
    for name in (*UNDECLARED, "GH_TOKEN", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "s")
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    step = CommandStepRun(run=["sh -c 'env | cut -d= -f1 > seen'"])

    asyncio.run(workbench.run(_command(run_id, step, PLAIN)))

    seen = set((_run_folder(tmp_path, run_id) / "seen").read_text().split())
    assert {"GH_TOKEN", "ANTHROPIC_API_KEY"} <= seen
    assert seen.isdisjoint(UNDECLARED)


def test_a_command_step_fails_at_the_first_failing_command_and_names_it_with_its_outputs_tail(
    tmp_path,
):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    step = CommandStepRun(run=["touch made", "sh -c 'echo broken >&2; exit 3'", "touch never"])

    result = asyncio.run(workbench.run(_command(run_id, step, PLAIN)))

    assert result == StepResult(
        ending=StepEnding.FAILED,
        summary="\"sh -c 'echo broken >&2; exit 3'\" exited with code 3.\nbroken",
    )
    assert (_run_folder(tmp_path, run_id) / "made").is_file()
    assert not (_run_folder(tmp_path, run_id) / "never").exists()


def test_a_command_still_running_at_the_steps_timeout_is_killed_and_the_step_times_out(tmp_path):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    step = CommandStepRun(run=["sleep 30", "touch never"], timeout_seconds=1)

    result = asyncio.run(asyncio.wait_for(workbench.run(_command(run_id, step, PLAIN)), 10))

    assert result == StepResult(
        ending=StepEnding.TIMED_OUT, summary="The commands ran past the step's timeout of 1s."
    )
    assert not (_run_folder(tmp_path, run_id) / "never").exists()


def _sleeper_script(pid_file: str) -> str:
    """Python snippet that atomically publishes its PID and sleeps until killed."""
    return (
        "import os, pathlib, time\n"
        f"pathlib.Path({pid_file + '.tmp'!r}).write_text(str(os.getpid()))\n"
        f"os.replace({pid_file + '.tmp'!r}, {pid_file!r})\n"
        "time.sleep(60)\n"
    )


def _process_ended(pid: int) -> bool:
    """True once *pid* is gone or a zombie within a bounded wait."""
    deadline = monotonic() + 5
    while True:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError, ProcessLookupError:
            return True
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return True
        if monotonic() > deadline:
            return False
        sleep(0.02)


def test_a_timed_out_command_kills_its_descendants_and_keeps_the_output_it_wrote(tmp_path):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    child = _sleeper_script("child.pid")
    parent = (
        "import pathlib, subprocess, sys, time\n"
        f"proc = subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "while not pathlib.Path('child.pid').exists():\n"
        "    time.sleep(0.01)\n"
        "print('still running', flush=True)\n"
        "proc.wait()\n"
    )
    step = CommandStepRun(
        run=[f"{shlex.quote(sys.executable)} -c {shlex.quote(parent)}"], timeout_seconds=1
    )

    result = asyncio.run(asyncio.wait_for(workbench.run(_command(run_id, step, PLAIN)), 10))
    child_pid = int((_run_folder(tmp_path, run_id) / "child.pid").read_text())

    try:
        assert result == StepResult(
            ending=StepEnding.TIMED_OUT,
            summary="The commands ran past the step's timeout of 1s.\nstill running",
        )
        assert _process_ended(child_pid)
    finally:
        with suppress(ProcessLookupError):
            os.kill(child_pid, signal.SIGKILL)


@pytest.mark.parametrize(
    ("popen_kwargs", "exit_code", "expected"),
    [
        ({"start_new_session": True}, 0, StepEnding.CLEAN),
        ({"env": {}}, 0, StepEnding.CLEAN),
        ({"env": {}}, 3, StepEnding.FAILED),
        ({"env": {}, "process_group": 0}, 0, StepEnding.CLEAN),
    ],
)
def test_a_command_step_kills_leftover_children_after_the_command_ends(
    tmp_path, popen_kwargs, exit_code, expected
):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    child = _sleeper_script("child.pid")
    parent = (
        "import pathlib, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], **{popen_kwargs!r})\n"
        "while not pathlib.Path('child.pid').exists():\n"
        "    time.sleep(0.01)\n"
        f"sys.exit({exit_code})\n"
    )
    step = CommandStepRun(run=[f"{shlex.quote(sys.executable)} -c {shlex.quote(parent)}"])

    result = asyncio.run(asyncio.wait_for(workbench.run(_command(run_id, step, PLAIN)), 10))
    child_pid = int((_run_folder(tmp_path, run_id) / "child.pid").read_text())

    try:
        assert result.ending is expected
        assert _process_ended(child_pid)
    finally:
        with suppress(ProcessLookupError):
            os.kill(child_pid, signal.SIGKILL)


def test_a_command_step_skips_output_reads_on_success_and_bounds_reads_on_failure(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    bytes_read: list[int] = []

    class _CountingFile:
        def __init__(self, inner: IO[bytes]) -> None:
            self._file = inner

        def read(self, size: int = -1) -> bytes:
            data = self._file.read(size)
            bytes_read.append(len(data))
            return data

        def __getattr__(self, name: str) -> object:
            return getattr(self._file, name)

    @contextmanager
    def counting_temp_file():
        with TemporaryFile() as inner:
            yield _CountingFile(inner)

    monkeypatch.setattr("kinby.core.steps.TemporaryFile", counting_temp_file)

    noisy_ok = "import sys; sys.stdout.write('é' * 100_000 + '\\nEND-MARKER\\n')"
    ok_step = CommandStepRun(run=[f"{shlex.quote(sys.executable)} -c {shlex.quote(noisy_ok)}"])
    ok_result = asyncio.run(workbench.run(_command(uuid4(), ok_step, PLAIN)))
    assert ok_result.ending is StepEnding.CLEAN
    assert bytes_read == []

    noisy_fail = noisy_ok + "; sys.exit(2)"
    fail_step = CommandStepRun(run=[f"{shlex.quote(sys.executable)} -c {shlex.quote(noisy_fail)}"])
    fail_result = asyncio.run(workbench.run(_command(uuid4(), fail_step, PLAIN)))
    assert fail_result.ending is StepEnding.FAILED
    assert fail_result.summary.endswith("END-MARKER")
    assert "\ufffd" not in fail_result.summary
    assert sum(bytes_read) <= 64 * 1024


def test_a_clean_command_step_does_not_signal_its_reaped_process_group(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    signalled: list[int] = []
    real_killpg = os.killpg

    def record_killpg(pgid: int, sig: int) -> None:
        signalled.append(pgid)
        real_killpg(pgid, sig)

    monkeypatch.setattr("kinby.core.steps.os.killpg", record_killpg)

    result = asyncio.run(workbench.run(_command(uuid4(), CommandStepRun(run=["true"]), PLAIN)))

    assert result.ending is StepEnding.CLEAN
    assert signalled == []


def test_a_command_that_crosses_the_deadline_during_launch_times_out(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    real_create = asyncio.create_subprocess_exec

    async def slow_launch(*args, **kwargs):
        process = await real_create(*args, **kwargs)
        await process.wait()
        # Cross the deadline synchronously so process.wait() returns without yielding to timeout_at.
        sleep(1.1)
        return process

    monkeypatch.setattr("kinby.core.steps.asyncio.create_subprocess_exec", slow_launch)

    step = CommandStepRun(run=["true"], timeout_seconds=1)
    result = asyncio.run(asyncio.wait_for(workbench.run(_command(uuid4(), step, PLAIN)), 10))

    assert result.ending is StepEnding.TIMED_OUT


def test_cancelling_a_command_during_startup_still_kills_its_descendants(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    folder = _run_folder(tmp_path, run_id)
    child = _sleeper_script("child.pid")
    started = asyncio.Event()

    async def cancelled_launch(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        env = kwargs["env"]
        cwd = kwargs["cwd"]
        assert isinstance(env, Mapping)
        assert isinstance(cwd, Path)
        subprocess.Popen([sys.executable, "-c", child], cwd=cwd, env=env, start_new_session=True)
        while not (cwd / "child.pid").exists():
            await asyncio.sleep(0.01)
        started.set()
        await asyncio.sleep(60)
        raise AssertionError("unreachable")

    monkeypatch.setattr("kinby.core.steps.asyncio.create_subprocess_exec", cancelled_launch)

    async def scenario() -> None:
        task = asyncio.create_task(
            workbench.run(_command(run_id, CommandStepRun(run=["true"]), PLAIN))
        )
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    child_pid = int((folder / "child.pid").read_text())

    try:
        assert _process_ended(child_pid)
    finally:
        with suppress(ProcessLookupError):
            os.kill(child_pid, signal.SIGKILL)


def test_a_command_that_cannot_start_fails_the_step(tmp_path):
    workbench = _workbench(tmp_path, None)
    step = CommandStepRun(run=["kinby-no-such-command --help"])

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN)))

    assert result.ending is StepEnding.FAILED
    assert result.summary.startswith('"kinby-no-such-command --help" could not start: ')


async def _when_made(path: Path) -> None:
    """Return once *path* exists."""
    async with asyncio.timeout(5):
        while not path.exists():
            await asyncio.sleep(0.01)


def test_a_step_call_sent_again_while_it_runs_waits_for_it_and_runs_it_once(tmp_path):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    step = CommandStepRun(run=["sh -c 'echo ran >> runs'", "sleep 0.3"])
    command = _command(run_id, step, PLAIN)
    runs = _run_folder(tmp_path, run_id) / "runs"

    async def scenario() -> tuple[StepResult, StepResult]:
        first = asyncio.create_task(workbench.run(command))
        await _when_made(runs)
        again = await workbench.run(command)
        return again, await first

    again, first = asyncio.run(scenario())

    assert again.ending is StepEnding.CLEAN
    assert again == first
    assert runs.read_text() == "ran\n"


def test_a_step_call_sent_again_after_it_finished_returns_its_result_also_after_a_restart(
    tmp_path,
):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    command = _command(run_id, CommandStepRun(run=["sh -c 'echo ran >> runs; exit 3'"]), PLAIN)

    first = asyncio.run(workbench.run(command))
    again = asyncio.run(workbench.run(command))
    after_the_restart = asyncio.run(_workbench(tmp_path, None).run(command))

    assert first.ending is StepEnding.FAILED
    assert again == first
    assert after_the_restart == first
    assert (_run_folder(tmp_path, run_id) / "runs").read_text() == "ran\n"


RESTARTED = StepResult(ending=StepEnding.FAILED, summary="The instance restarted during the step.")


def test_a_step_call_its_workbench_restarted_during_answers_failed(tmp_path):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    step = CommandStepRun(run=["sh -c 'echo ran >> runs'", "sleep 0.3"])
    command = _command(run_id, step, PLAIN)
    runs = _run_folder(tmp_path, run_id) / "runs"

    async def scenario() -> StepResult:
        cut_short = asyncio.create_task(workbench.run(command))
        await _when_made(runs)
        answer = await _workbench(tmp_path, None).run(command)
        await cut_short
        return answer

    assert asyncio.run(scenario()) == RESTARTED
    assert runs.read_text() == "ran\n"


def test_a_step_call_its_workbench_shut_down_during_answers_failed_after_the_restart(tmp_path):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    command = _command(run_id, CommandStepRun(run=["sh -c 'echo ran >> runs'", "sleep 5"]), PLAIN)
    runs = _run_folder(tmp_path, run_id) / "runs"

    async def shut_down() -> bool:
        cut_short = asyncio.create_task(workbench.run(command))
        await _when_made(runs)
        # Cancel every task, as the event loop's shutdown does.
        running = asyncio.all_tasks() - {asyncio.current_task()}
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        return cut_short.cancelled()

    cancelled = asyncio.run(shut_down())
    answer = asyncio.run(_workbench(tmp_path, None).run(command))

    assert cancelled
    assert answer == RESTARTED
    assert runs.read_text() == "ran\n"


@pytest.mark.parametrize(
    ("step", "attempt"), [("review", 1), ("command", None)], ids=["next-step", "ended-call"]
)
def test_a_runs_next_step_call_lets_go_of_the_answer_it_held(tmp_path, step, attempt):
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()
    command = _command(run_id, CommandStepRun(run=["sh -c 'echo ran >> runs'"]), PLAIN)
    origin = command.origin.model_copy(update={"step": step})
    next_call = _command(run_id, CommandStepRun(run=["true"]), PLAIN).model_copy(
        update={"origin": origin, "attempt": attempt}
    )

    for call in (command, next_call, command):
        asyncio.run(workbench.run(call))

    assert (_run_folder(tmp_path, run_id) / "runs").read_text() == "ran\nran\n"


def test_a_code_step_runs_the_factorys_tool_as_its_folder_holds_it_at_each_step(tmp_path):
    workbench = _workbench(tmp_path, None)
    factory = tmp_path / "factories" / "tickets"
    write_factory(factory, {"tools/label.py": LABEL.format(label="triaged")})
    run_id = uuid4()
    step = CodeStepRun(call="label_issue")

    first = asyncio.run(workbench.run(_command(run_id, step, PLAIN)))
    (factory / "tools" / "label.py").write_text(LABEL.format(label="ready"), encoding="utf-8")
    edited = asyncio.run(workbench.run(_command(run_id, step, PLAIN, attempt=2)))

    assert first == StepResult(ending=StepEnding.CLEAN, values={"label": "triaged 12"})
    assert edited == StepResult(ending=StepEnding.CLEAN, values={"label": "ready 12"})


def test_a_code_step_runs_the_tool_of_the_factory_version_its_run_keeps(tmp_path):
    workbench = _workbench(tmp_path, None)
    version = "a" * 40
    factories = tmp_path / "factories"
    write_factory(factories / "tickets", {"tools/label.py": LABEL.format(label="latest")})
    kept = factories / ".versions" / "tickets" / version
    write_factory(kept, {"tools/label.py": LABEL.format(label="kept")})
    command = _command(uuid4(), CodeStepRun(call="label_issue"), PLAIN)

    result = asyncio.run(workbench.run(command.model_copy(update={"version": version})))

    assert result.values == {"label": "kept 12"}


def test_a_code_step_runs_a_tool_of_the_factory_kinby_ships_when_the_hub_holds_none(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "shipped" / "tickets", {"tools/label.py": LABEL.format(label="new")})

    result = asyncio.run(workbench.run(_command(uuid4(), CodeStepRun(call="label_issue"), PLAIN)))

    assert result.values == {"label": "new 12"}


def test_a_code_step_fails_when_the_factory_has_no_such_tool(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"tools/label.py": LABEL.format(label="x")})

    result = asyncio.run(workbench.run(_command(uuid4(), CodeStepRun(call="close_issue"), PLAIN)))

    assert result == StepResult(
        ending=StepEnding.FAILED,
        summary='Tool "close_issue" is not one of factory "tickets"\'s tools.',
    )


GITHUB = '''\
from kinby.plugins.hooks import HookResult
from kinby.plugins.tools import tool


@tool(write=True)
def open_pull_request(branch: str, issue: int) -> dict[str, str]:
    """Open the pull request of the branch."""
    if branch == "broken":
        raise RuntimeError("GitHub refused the pull request")
    return {"pr": f"{branch} closes {issue}"}


@tool(write=True)
def read_review(issue: int) -> HookResult:
    """Read the review of the issue's pull request."""
    return HookResult(values={"reviewed": True}, outcome="changes")
'''


def _code_step(tmp_path: Path, call: str, branch: str) -> StepResult:
    """Run the GitHub tool *call* as a code step of a run whose earlier step named *branch*."""
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"tools/github.py": GITHUB})
    command = _command(uuid4(), CodeStepRun(call=call), PLAIN)
    return asyncio.run(workbench.run(command.model_copy(update={"results": {"branch": branch}})))


def test_a_code_step_calls_its_tool_with_the_work_item_and_the_runs_values(tmp_path):
    result = _code_step(tmp_path, "open_pull_request", "agent/12")

    assert result == StepResult(ending=StepEnding.CLEAN, values={"pr": "agent/12 closes 12"})


def test_a_code_steps_tool_names_an_outcome_by_returning_a_hook_result(tmp_path):
    result = _code_step(tmp_path, "read_review", "agent/12")

    assert result == StepResult(
        ending=StepEnding.CLEAN, outcome="changes", values={"reviewed": True}
    )


def test_a_code_step_whose_tool_raises_fails_and_says_why(tmp_path):
    result = _code_step(tmp_path, "open_pull_request", "broken")

    assert result == StepResult(
        ending=StepEnding.FAILED,
        summary='Tool "open_pull_request" failed: RuntimeError: GitHub refused the pull request',
    )


@pytest.mark.parametrize(
    ("step", "ending"),
    [
        (CommandStepRun(run=["touch draft.md"]), StepEnding.CLEAN),
        (CommandStepRun(run=["touch draft.md", "false"]), StepEnding.FAILED),
        (
            CommandStepRun(run=["touch draft.md", "sleep 5"], timeout_seconds=1),
            StepEnding.TIMED_OUT,
        ),
    ],
)
def test_a_check_records_values_from_the_runs_folder_however_the_step_ended(tmp_path, step, ending):
    workbench = _workbench(tmp_path, str(_seed(tmp_path)))
    write_factory(tmp_path / "factories" / "tickets", {"hooks/drafted.py": CHECK})

    result = asyncio.run(workbench.run(_command(uuid4(), step, BRANCH, check="drafted")))

    assert result.ending is ending
    assert result.values == {"ending": ending.value, "drafted": True, "issue": 12}
    assert result.outcome is None


def test_a_check_names_the_outcome_the_run_takes(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"hooks/drafted.py": CHECK})
    step = CommandStepRun(run=["true"])

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN, check="drafted")))

    assert result == StepResult(
        ending=StepEnding.CLEAN,
        summary="Every command exited with code 0.",
        outcome="redraft",
        values={"ending": "clean", "drafted": False, "issue": 12},
    )


def test_a_check_joins_its_values_to_a_code_steps(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(
        tmp_path / "factories" / "tickets",
        {"tools/label.py": LABEL.format(label="triaged"), "hooks/drafted.py": CHECK},
    )
    step = CodeStepRun(call="label_issue")

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN, check="drafted")))

    assert result.values == {
        "label": "triaged 12",
        "ending": "clean",
        "drafted": False,
        "issue": 12,
    }


def test_a_check_that_raises_fails_the_step_and_says_why(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"hooks/drafted.py": CHECK})
    step = CommandStepRun(run=["true"])

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN, check="refused")))

    assert result == StepResult(
        ending=StepEnding.FAILED,
        summary='Every command exited with code 0.\nCheck "refused" failed: '
        "ValueError: the draft has no title",
    )


def test_a_check_that_records_nothing_leaves_the_steps_own_result(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"hooks/drafted.py": CHECK})
    step = CommandStepRun(run=["true"])

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN, check="silent")))

    assert result == StepResult(
        ending=StepEnding.CLEAN, summary="Every command exited with code 0."
    )


@pytest.mark.parametrize(
    ("check", "reason"),
    [
        ("refused", 'Check "refused" failed: ValueError: the draft has no title'),
        ("approved", 'Check "approved" is not one of factory "tickets"\'s hooks.'),
    ],
    ids=["raises", "missing"],
)
def test_a_timed_out_step_whose_check_fails_still_times_out(tmp_path, check, reason):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"hooks/drafted.py": CHECK})
    step = CommandStepRun(run=["sleep 30"], timeout_seconds=1)

    result = asyncio.run(
        asyncio.wait_for(workbench.run(_command(uuid4(), step, PLAIN, check=check)), 10)
    )

    assert result == StepResult(
        ending=StepEnding.TIMED_OUT,
        summary=f"The commands ran past the step's timeout of 1s.\n{reason}",
    )


LARGE = """\
from kinby.plugins.hooks import HookResult, StepEnd, hook


@hook
def long_winded(end: StepEnd) -> HookResult:
    raise RuntimeError("first words " + "x" * 5_000_000 + " last words")


@hook
def heavy(end: StepEnd) -> HookResult:
    return HookResult(values={"diff": "x" * 2_000_000})
"""


def test_a_long_summary_keeps_its_start_and_its_end_and_says_how_much_was_cut(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"hooks/large.py": LARGE})
    step = CommandStepRun(run=["true"])

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN, check="long_winded")))

    assert result.ending is StepEnding.FAILED
    assert len(result.summary) < 16_100
    assert result.summary.startswith(
        'Every command exited with code 0.\nCheck "long_winded" failed: RuntimeError: first '
    )
    assert result.summary.endswith("x last words")
    assert re.search(r"\n\[4,98\d,\d{3} characters cut\]\n", result.summary)


def test_a_result_too_large_to_send_fails_the_step_and_names_its_size(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"hooks/large.py": LARGE})
    step = CommandStepRun(run=["true"])

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN, check="heavy")))

    assert result.ending is StepEnding.FAILED
    assert result.values == {}
    assert re.fullmatch(
        r"Every command exited with code 0\.\n"
        r"The step's result is 2,000,\d{3} bytes, over the 1,048,576-byte limit\.",
        result.summary,
    )


def test_a_check_the_factorys_folder_does_not_hold_fails_the_step(tmp_path):
    check = "approved"
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"hooks/drafted.py": CHECK})
    step = CommandStepRun(run=["true"])

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN, check=check)))

    assert result == StepResult(
        ending=StepEnding.FAILED,
        summary=f'Every command exited with code 0.\nCheck "{check}" is not one of factory '
        '"tickets"\'s hooks.',
    )


#: What Claude Code streams for a run that implemented the issue in session claude-1.
CLAUDE_STREAM = [
    {"type": "system", "subtype": "init", "session_id": "claude-1"},
    {"type": "assistant", "message": {"id": "m1", "model": "claude-opus-5-5", "usage": {}}},
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "session_id": "claude-1",
        "result": "Implemented issue 7.",
        "num_turns": 3,
        "modelUsage": {
            "claude-opus-5-5": {
                "inputTokens": 100,
                "outputTokens": 20,
                "cacheReadInputTokens": 50,
                "cacheCreationInputTokens": 10,
            }
        },
    },
]
#: What Codex streams for the same run, in thread codex-1.
CODEX_STREAM = [
    {"type": "thread.started", "thread_id": "codex-1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "Done."}},
    {
        "type": "item.completed",
        "item": {"id": "i2", "type": "agent_message", "text": "Implemented issue 7."},
    },
    {
        "type": "turn.completed",
        "usage": {"input_tokens": 160, "cached_input_tokens": 50, "output_tokens": 20},
    },
]
#: What agy streams for the same run, in conversation agy-1, its answer in two deltas.
AGY_STREAM = [
    {
        "event": "init",
        "conversation_id": "agy-1",
        "init": {"cwd": "/run", "permission_mode": "always-proceed", "model": "gemini-4-neon-high"},
    },
    {
        "event": "step_update",
        "step_update": {"conversation_id": "agy-1", "step_index": 0, "step_type": "user_input"},
    },
    {
        "event": "step_update",
        "step_update": {
            "conversation_id": "agy-1",
            "step_index": 2,
            "state": "ACTIVE",
            "step_type": "agent_response",
            "text_delta": "Implemented ",
        },
    },
    {
        "event": "step_update",
        "step_update": {
            "conversation_id": "agy-1",
            "step_index": 2,
            "state": "DONE",
            "step_type": "agent_response",
            "text_delta": "issue 7.\n",
        },
    },
    {
        "event": "result",
        "result": {
            "conversation_id": "agy-1",
            "status": "SUCCESS",
            "response": "Implemented issue 7.\n",
            "num_turns": 1,
            "usage": {
                "input_tokens": 110,
                "output_tokens": 20,
                "thinking_tokens": 15,
                "cache_read_tokens": 50,
                "total_tokens": 130,
            },
        },
    },
]
#: The API keys a client would bill over its subscription login, all set for every stub client.
API_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY")
#: Where agy keeps its token, under the home the stub client runs in.
AGY_TOKEN = Path(".gemini") / "antigravity-cli" / "antigravity-oauth-token"


def stub_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, then: str) -> Path:
    """Put an executable *name* first on PATH that records how it was called, then runs *then*.
    The client runs in a home of the test's own.

    Returns the file each call is recorded in, one JSON object per line.
    """
    calls = tmp_path / f"{name}.calls"
    executable = tmp_path / "bin" / name
    executable.parent.mkdir(exist_ok=True)
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, re, sys, time\n"
        "from pathlib import Path\n"
        f"token = Path.home() / {str(AGY_TOKEN)!r}\n"
        f"with open({str(calls)!r}, 'a') as calls:\n"
        "    json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'stdin': sys.stdin.read(),\n"
        f"               'secrets': sorted(name for name in os.environ\n"
        f"                                 if re.search({SECRET_NAME.pattern!r}, name, re.I)),\n"
        "               'agy_token': token.read_text() if token.is_file() else None,\n"
        "               'config_dir': os.environ.get('CLAUDE_CONFIG_DIR'),\n"
        "               'no_background':\n"
        "                   os.environ.get('CLAUDE_CODE_DISABLE_BACKGROUND_TASKS'),\n"
        "               'command_limit': os.environ.get('BASH_MAX_TIMEOUT_MS'),\n"
        "               'command_default': os.environ.get('BASH_DEFAULT_TIMEOUT_MS'),\n"
        "               'kinby': {name: value for name, value in os.environ.items()\n"
        "                         if name.startswith('KINBY_')}},\n"
        "              calls)\n"
        "    calls.write('\\n')\n"
        f"{then}\n"
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{executable.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for variable in API_KEYS:
        monkeypatch.setenv(variable, "sk-test")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", raising=False)
    monkeypatch.delenv("BASH_MAX_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("BASH_DEFAULT_TIMEOUT_MS", raising=False)
    return calls


def streaming(events: Sequence[Mapping[str, object]]) -> str:
    """The stub's body that streams *events* as JSON lines and exits with code zero."""
    return "".join(f"print({json.dumps(json.dumps(event))})\n" for event in events)


@dataclass(frozen=True)
class ClientCall:
    """How the stub client was called."""

    argv: list[str]
    cwd: str
    stdin: str
    #: The variables named like secrets the client saw, sorted.
    secrets: list[str]
    #: The token agy found in its home, when there was one.
    agy_token: str | None
    #: Where Claude keeps its sessions, when the client was told.
    config_dir: str | None
    #: Set when Claude may leave no command running in the background.
    no_background: str | None
    #: The longest Claude may wait for one command, in milliseconds.
    command_limit: str | None
    #: How long Claude waits for a command that names no timeout, in milliseconds.
    command_default: str | None
    #: The kinby variables the client saw, by name.
    kinby: dict[str, str]


def recorded_calls(calls: Path) -> list[ClientCall]:
    return [ClientCall(**json.loads(line)) for line in calls.read_text().splitlines()]


IMPLEMENT = ClientStepRun(
    client=CodingClient.CLAUDE,
    prompt="Implement the issue.",
    timeout_seconds=30,
    model="claude-opus-5-5",
    effort=ReasoningEffort.HIGH,
)
CODEX_IMPLEMENT = IMPLEMENT.model_copy(
    update={"client": CodingClient.CODEX, "model": "gpt-5.5-codex"}
)
AGY_IMPLEMENT = IMPLEMENT.model_copy(
    update={"client": CodingClient.AGY, "model": "gemini-4-neon-high"}
)


def test_an_agent_step_runs_its_coding_client_in_the_run_folder_with_its_prompt(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, str(_seed(tmp_path)))
    calls = stub_client(tmp_path, monkeypatch, "claude", streaming(CLAUDE_STREAM))

    result = asyncio.run(workbench.run(_command(uuid4(), IMPLEMENT, BRANCH)))

    [called] = recorded_calls(calls)
    assert result.model_copy(update={"usage": None}) == StepResult(
        ending=StepEnding.CLEAN, summary="Implemented issue 7.", session="claude-1"
    )
    assert called.cwd == str(tmp_path / "workbench" / "worktrees" / "tickets" / "issue-12")
    assert called.stdin.startswith("Implement the issue.\n")
    assert '{"work_item": {"issue": 12}, "results": {}}' in called.stdin
    assert called.argv[-4:] == ["--model", "claude-opus-5-5", "--effort", "high"]
    assert called.config_dir == str(tmp_path / "workbench" / ".state" / "claude")


def test_an_agent_step_tells_its_coding_client_how_to_search_the_owners_memory_for_the_run(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "claude", streaming(CLAUDE_STREAM))
    route = {
        "KINBY_HUB_URL": "http://hub:8080/instances/cec/hub",
        "KINBY_HUB_SCOPES": "workbench:memory",
        "KINBY_CONTROL_TOKEN": "control",
    }
    for name, value in route.items():
        monkeypatch.setenv(name, value)
    run_id = uuid4()

    asyncio.run(workbench.run(_command(run_id, IMPLEMENT, PLAIN, attempt=2)))

    [called] = recorded_calls(calls)
    assert "kinby memory search <query>" in called.stdin
    assert "kinby memory open <node>" in called.stdin
    assert "the owner of your run's line" in called.stdin
    session = route | {
        "KINBY_CONTROL_TOKEN": None,
        "KINBY_RUN": str(run_id),
        "KINBY_STEP": IMPLEMENT.kind,
        "KINBY_ATTEMPT": "2",
    }
    assert {name: called.kinby.get(name) for name in session} == session


def test_an_agent_steps_result_carries_what_its_coding_client_spent(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"hooks/drafted.py": CHECK})
    stub_client(tmp_path, monkeypatch, "claude", streaming(CLAUDE_STREAM))

    result = asyncio.run(workbench.run(_command(uuid4(), IMPLEMENT, PLAIN, check="refused")))

    assert result.ending is StepEnding.FAILED
    assert result.usage is not None and result.usage.delegated_run is not None
    ran = result.usage.delegated_run
    assert (ran.usage_source, ran.models, ran.session) == (
        UsageSource.CLAUDE_SUBSCRIPTION,
        ["claude-opus-5-5"],
        "claude-1",
    )
    assert (ran.input_tokens, ran.output_tokens) == (160, 20)
    assert result.usage.api is None


@pytest.mark.parametrize(
    ("step", "stream", "session", "arguments"),
    [
        (IMPLEMENT, CLAUDE_STREAM, "claude-1", ["--resume", "claude-1"]),
        (CODEX_IMPLEMENT, CODEX_STREAM, "codex-1", ["exec", "resume", "codex-1", "-"]),
        (AGY_IMPLEMENT, AGY_STREAM, "agy-1", ["--conversation", "agy-1"]),
    ],
    ids=["claude", "codex", "agy"],
)
def test_an_agent_step_that_resumes_continues_the_session_it_names(
    tmp_path, monkeypatch, step, stream, session, arguments
):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, step.client, streaming(stream))
    fix = step.model_copy(update={"resume": session})

    result = asyncio.run(workbench.run(_command(uuid4(), fix, PLAIN)))

    [called] = recorded_calls(calls)
    assert (result.ending, result.session) == (StepEnding.CLEAN, session)
    assert [argument for argument in called.argv if argument in arguments] == arguments


def _skill(name: str, description: str) -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\nDo it.\n"


def test_an_agent_step_offers_the_factorys_skills_and_the_workbenchs_picks(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    owned = "skills/implement-ticket/SKILL.md"
    picked = "skills/tdd/SKILL.md"
    write_factory(tmp_path / "factories" / "tickets", {owned: _skill("implement-ticket", "Ship.")})
    write_factory(tmp_path / "workbench", {picked: _skill("tdd", "Test first.")})
    calls = stub_client(tmp_path, monkeypatch, "claude", streaming(CLAUDE_STREAM))

    asyncio.run(workbench.run(_command(uuid4(), IMPLEMENT, PLAIN)))

    [called] = recorded_calls(calls)
    assert f"- implement-ticket ({tmp_path / 'factories' / 'tickets' / owned}): Ship." in (
        called.stdin
    )
    assert f"- tdd ({tmp_path / 'workbench' / picked}): Test first." in called.stdin


@pytest.mark.parametrize("check", [None, "approved"], ids=["unchecked", "missing-check"])
def test_an_agent_step_the_plan_refused_ends_limited_until_its_window_resets(
    tmp_path, monkeypatch, check
):
    workbench = _workbench(tmp_path, None)
    resets_at = datetime(2030, 1, 1, 12, tzinfo=UTC)
    refused = [
        {
            "type": "rate_limit_event",
            "rate_limit_info": {"status": "rejected", "resetsAt": int(resets_at.timestamp())},
        },
        {"type": "result", "subtype": "error", "is_error": True, "session_id": "claude-2"},
    ]
    stub_client(tmp_path, monkeypatch, "claude", streaming(refused) + "sys.exit(1)")

    result = asyncio.run(workbench.run(_command(uuid4(), IMPLEMENT, PLAIN, check=check)))

    assert (result.ending, result.resets_at) == (StepEnding.LIMITED, resets_at)


@pytest.mark.parametrize(
    ("step", "stream", "session", "arguments", "config_dir"),
    [
        (
            IMPLEMENT,
            CLAUDE_STREAM,
            "claude-1",
            ["-p", "--permission-mode", "acceptEdits"],
            "claude",
        ),
        (
            CODEX_IMPLEMENT,
            CODEX_STREAM,
            "codex-1",
            ["exec", "--json", "--dangerously-bypass-approvals-and-sandbox"],
            None,
        ),
        (
            AGY_IMPLEMENT,
            AGY_STREAM,
            "agy-1",
            [
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--dangerously-skip-permissions",
            ],
            None,
        ),
    ],
    ids=["claude", "codex", "agy"],
)
def test_an_agent_step_runs_each_coding_client_on_its_login_and_keeps_its_session(
    tmp_path, monkeypatch, step, stream, session, arguments, config_dir
):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, step.client, streaming(stream))
    run_id = uuid4()

    result = asyncio.run(workbench.run(_command(run_id, step, PLAIN)))

    [called] = recorded_calls(calls)
    assert result.model_copy(update={"usage": None}) == StepResult(
        ending=StepEnding.CLEAN, summary="Implemented issue 7.", session=session
    )
    assert called.argv[: len(arguments)] == arguments
    assert called.cwd == str(_run_folder(tmp_path, run_id))
    assert called.secrets == []
    assert called.config_dir == (config_dir and str(tmp_path / "workbench" / ".state" / config_dir))


@pytest.mark.parametrize(
    ("step", "stream", "seen"),
    [
        (IMPLEMENT, CLAUDE_STREAM, ["CLAUDE_CODE_OAUTH_TOKEN", "GH_TOKEN"]),
        (CODEX_IMPLEMENT, CODEX_STREAM, ["GH_TOKEN"]),
        (AGY_IMPLEMENT, AGY_STREAM, ["GH_TOKEN"]),
    ],
    ids=["claude", "codex", "agy"],
)
def test_a_coding_client_gets_the_factorys_secrets_and_its_own_token_and_no_other_secret(
    tmp_path, monkeypatch, step, stream, seen
):
    declare_secrets(tmp_path)
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, step.client, streaming(stream))
    for name in (*UNDECLARED, "GH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "s")

    asyncio.run(workbench.run(_command(uuid4(), step, PLAIN)))

    [called] = recorded_calls(calls)
    assert called.secrets == seen


@pytest.mark.parametrize(
    ("step", "flags"),
    [
        (IMPLEMENT, [["--model", "claude-opus-5-5"], ["--effort", "high"]]),
        (
            CODEX_IMPLEMENT,
            [["--model", "gpt-5.5-codex"], ["--config", "model_reasoning_effort=high"]],
        ),
        (AGY_IMPLEMENT, [["--model", "gemini-4-neon-high"], ["--effort", "high"]]),
    ],
    ids=["claude", "codex", "agy"],
)
def test_an_agent_step_runs_its_coding_client_with_the_steps_model_and_effort(
    tmp_path, monkeypatch, step, flags
):
    workbench = _workbench(tmp_path, None)
    streams = {
        CodingClient.CLAUDE: CLAUDE_STREAM,
        CodingClient.CODEX: CODEX_STREAM,
        CodingClient.AGY: AGY_STREAM,
    }
    calls = stub_client(tmp_path, monkeypatch, step.client, streaming(streams[step.client]))

    asyncio.run(workbench.run(_command(uuid4(), step, PLAIN)))

    [called] = recorded_calls(calls)
    for flag in flags:
        at = called.argv.index(flag[0])
        assert called.argv[at : at + 2] == flag


def test_a_claude_step_runs_every_command_in_the_foreground_for_as_long_as_the_step_may_take(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "claude", streaming(CLAUDE_STREAM))

    asyncio.run(workbench.run(_command(uuid4(), IMPLEMENT, PLAIN)))

    [called] = recorded_calls(calls)
    assert (called.no_background, called.command_limit, called.command_default) == (
        "1",
        "30000",
        "30000",
    )


def test_an_agent_steps_prompt_has_no_skills_catalogue_when_there_are_no_skills(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "claude", streaming(CLAUDE_STREAM))

    asyncio.run(workbench.run(_command(uuid4(), IMPLEMENT, PLAIN)))

    [called] = recorded_calls(calls)
    assert "# Skills" not in called.stdin


def test_an_agent_steps_prompt_says_to_keep_a_lingering_process_off_a_pipe(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "claude", streaming(CLAUDE_STREAM))

    asyncio.run(workbench.run(_command(uuid4(), IMPLEMENT, PLAIN)))

    [called] = recorded_calls(calls)
    assert "# Commands" in called.stdin
    assert "to a file" in called.stdin


QUICK = IMPLEMENT.model_copy(update={"timeout_seconds": 1})


@pytest.mark.parametrize(
    ("step", "then", "ending", "session"),
    [
        (IMPLEMENT, streaming(CLAUDE_STREAM), StepEnding.CLEAN, "claude-1"),
        (IMPLEMENT, 'print(\'{"type": "result", "subtype": "succ\')', StepEnding.CLEAN, None),
        (QUICK, streaming(CLAUDE_STREAM[:2]) + "time.sleep(10)", StepEnding.TIMED_OUT, None),
        (
            IMPLEMENT,
            streaming(CLAUDE_STREAM[:2]) + "sys.stdout.flush()\nos.kill(os.getpid(), 9)",
            StepEnding.FAILED,
            None,
        ),
    ],
    ids=["clean", "malformed", "timeout", "kill"],
)
def test_an_agent_steps_check_records_its_result_however_the_client_ended(
    tmp_path, monkeypatch, step, then, ending, session
):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"hooks/drafted.py": CHECK})
    stub_client(tmp_path, monkeypatch, "claude", then)

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN, check="drafted")))

    assert result.ending is ending
    assert result.outcome == "redraft"
    assert result.values == {"ending": ending.value, "drafted": False, "issue": 12}
    assert result.session == session


def test_a_client_that_runs_past_its_timeout_is_killed_and_ends_the_attempt_as_a_timeout(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    stub_client(tmp_path, monkeypatch, "codex", "time.sleep(1.5)\nopen('late', 'w').close()")
    run_id = uuid4()
    step = CODEX_IMPLEMENT.model_copy(update={"timeout_seconds": 1})

    async def scenario() -> StepResult:
        result = await workbench.run(_command(run_id, step, PLAIN))
        await asyncio.sleep(1)
        return result

    result = asyncio.run(scenario())

    assert (result.ending, result.summary) == (
        StepEnding.TIMED_OUT,
        "codex ran past its 1-second timeout and was killed.",
    )
    assert not (_run_folder(tmp_path, run_id) / "late").exists()


def test_an_agent_step_kills_what_its_client_left_running_outside_its_process_group(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    left = (
        "import subprocess\n"
        "subprocess.Popen([sys.executable, '-c',"
        ' \'import time; time.sleep(1); open("late", "w").close()\'],'
        " start_new_session=True)\n"
    )
    stub_client(tmp_path, monkeypatch, "claude", left + streaming(CLAUDE_STREAM))
    run_id = uuid4()

    async def scenario() -> StepResult:
        result = await workbench.run(_command(run_id, IMPLEMENT, PLAIN))
        await asyncio.sleep(1.5)
        return result

    assert asyncio.run(scenario()).ending is StepEnding.CLEAN
    assert not (_run_folder(tmp_path, run_id) / "late").exists()


def _resume_failing(error: str) -> str:
    """The stub's body that exits 1 with *error* when resuming, and otherwise implements."""
    return (
        "if '--resume' in sys.argv:\n"
        f"    sys.stderr.write({error!r})\n"
        "    sys.exit(1)\n"
        f"{streaming(CLAUDE_STREAM)}"
    )


LOST = "No conversation found with session ID: claude-0\n"


def test_a_claude_step_whose_session_was_lost_runs_once_more_in_a_new_session(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "claude", _resume_failing(LOST))
    fix = IMPLEMENT.model_copy(update={"resume": "claude-0"})

    result = asyncio.run(workbench.run(_command(uuid4(), fix, PLAIN)))

    assert result.model_copy(update={"usage": None}) == StepResult(
        ending=StepEnding.CLEAN,
        summary="Implemented issue 7.\nSession claude-0 was lost, so claude ran in a new one.",
        session="claude-1",
    )
    resumed, started = recorded_calls(calls)
    assert resumed.argv[-2:] == ["--resume", "claude-0"]
    assert "--resume" not in started.argv
    assert started.stdin == resumed.stdin


def test_a_claude_step_whose_session_was_lost_runs_again_only_until_the_steps_timeout(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    stub_client(tmp_path, monkeypatch, "claude", "time.sleep(0.6)\n" + _resume_failing(LOST))
    fix = QUICK.model_copy(update={"resume": "claude-0"})

    result = asyncio.run(workbench.run(_command(uuid4(), fix, PLAIN)))

    assert (result.ending, result.summary) == (
        StepEnding.TIMED_OUT,
        "claude ran past its 1-second timeout and was killed.\n"
        "Session claude-0 was lost, so claude ran in a new one.",
    )


def test_a_resumed_claude_step_that_fails_otherwise_runs_only_once(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "claude", _resume_failing("Credit balance low\n"))
    fix = IMPLEMENT.model_copy(update={"resume": "claude-0"})

    result = asyncio.run(workbench.run(_command(uuid4(), fix, PLAIN)))

    assert (result.ending, result.summary) == (
        StepEnding.FAILED,
        "claude exited with code 1.\nCredit balance low",
    )
    assert len(recorded_calls(calls)) == 1


def _transcript(workbench: WorkbenchSteps, run_id: UUID, cursor: int = 0) -> FactoryRunTranscript:
    command = FactoryRunTranscriptCommand(run_id=run_id, step="client", attempt=1, cursor=cursor)
    return asyncio.run(workbench.transcript(command))


def test_an_agent_steps_attempt_keeps_the_clients_events_as_its_transcript(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    cut_off = 'sys.stdout.write(\'{"type": "assist\')\n'
    stub_client(tmp_path, monkeypatch, "claude", streaming(CLAUDE_STREAM) + cut_off)
    run_id = uuid4()

    asyncio.run(workbench.run(_command(run_id, IMPLEMENT, PLAIN)))

    assert _transcript(workbench, run_id) == FactoryRunTranscript(events=CLAUDE_STREAM, cursor=None)
    assert _transcript(workbench, uuid4()) == FactoryRunTranscript(events=[], cursor=None)


def test_agy_reads_its_prompt_as_one_user_message_on_its_input(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "agy", streaming(AGY_STREAM))

    asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    [called] = recorded_calls(calls)
    [line] = called.stdin.splitlines()
    message = json.loads(line)
    assert message["event"] == "user"
    assert message["message"]["content"].startswith("Implement the issue.\n")
    assert "-p" not in called.argv


def test_an_agy_steps_result_carries_what_its_conversation_spent_on_the_antigravity_plan(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    stub_client(tmp_path, monkeypatch, "agy", streaming(AGY_STREAM))

    result = asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    assert result.usage is not None and result.usage.delegated_run is not None
    ran = result.usage.delegated_run
    assert (ran.usage_source, ran.client, ran.models, ran.session, ran.client_turns) == (
        UsageSource.ANTIGRAVITY_SUBSCRIPTION,
        "agy",
        ["gemini-4-neon-high"],
        "agy-1",
        1,
    )
    # agy's input leaves out what it read from cache, and its output counts its thinking.
    assert (ran.input_tokens, ran.output_tokens, ran.cache_read_tokens) == (160, 20, 50)


def test_agy_signs_in_with_its_token_variable_written_where_only_agy_reads_it(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "agy", streaming(AGY_STREAM))
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_TOKEN", '{"refresh_token": "r"}')

    asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    [called] = recorded_calls(calls)
    kept = tmp_path / "workbench" / ".state" / "agy" / AGY_TOKEN.relative_to(".gemini")
    assert called.agy_token == kept.read_text() == '{"refresh_token": "r"}'
    assert kept.stat().st_mode & 0o777 == 0o600
    assert "ANTIGRAVITY_OAUTH_TOKEN" not in called.secrets


@pytest.mark.parametrize("variable", [None, ""], ids=["unset", "empty"])
def test_agy_keeps_its_state_and_the_token_already_there_in_the_workbenchs_state(
    tmp_path, monkeypatch, variable
):
    workbench = _workbench(tmp_path, None)
    state = tmp_path / "workbench" / ".state" / "agy"
    token = state / AGY_TOKEN.relative_to(".gemini")
    token.parent.mkdir(parents=True)
    token.write_text("{}")
    keeps = (
        "(Path.home() / '.gemini' / 'antigravity-cli' / 'conversations').mkdir()\n"
        "(Path.home() / '.gemini' / 'config' / 'config.json').write_text('{}')\n"
    )
    calls = stub_client(tmp_path, monkeypatch, "agy", keeps + streaming(AGY_STREAM))
    if variable is not None:
        monkeypatch.setenv("ANTIGRAVITY_OAUTH_TOKEN", variable)

    asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))
    asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    first, again = recorded_calls(calls)
    assert first.agy_token == again.agy_token == token.read_text() == "{}"
    assert (state / "antigravity-cli" / "conversations").is_dir()
    assert (state / "config" / "config.json").is_file()


def test_agy_does_not_start_over_state_of_its_own_in_the_home(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "agy", streaming(AGY_STREAM))
    own = tmp_path / "home" / AGY_TOKEN
    own.parent.mkdir(parents=True)
    own.write_text("{}")

    result = asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    assert result.ending is StepEnding.FAILED
    assert result.summary.startswith("agy could not start: ")
    assert own.read_text() == "{}"
    assert not calls.exists()


def test_agy_does_not_take_the_home_from_another_instances_running_agy(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "agy", streaming(AGY_STREAM))
    gemini = tmp_path / "home" / ".gemini"
    other = tmp_path / "other" / "agy"
    for name in ("antigravity-cli", "config"):
        (other / name).mkdir(parents=True)
        gemini.mkdir(parents=True, exist_ok=True)
        (gemini / name).symlink_to(other / name)

    with (gemini / "kinby-agy.lock").open("w") as running:
        fcntl.flock(running, fcntl.LOCK_SH)
        result = asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    assert result.ending is StepEnding.FAILED
    assert result.summary == (
        "agy could not start: agy is running for another instance that shares this home"
    )
    assert (gemini / "antigravity-cli").readlink() == other / "antigravity-cli"
    assert not calls.exists()


def test_agy_holds_the_home_lock_while_running_and_releases_it_on_exit(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    probe = tmp_path / "lock-state"
    check_lock = (
        "import fcntl\n"
        "with (Path.home() / '.gemini' / 'kinby-agy.lock').open('r+') as lock:\n"
        "    try:\n"
        "        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    except BlockingIOError:\n"
        "        state = 'held'\n"
        "    else:\n"
        "        state = 'free'\n"
        f"Path({str(probe)!r}).write_text(state)\n"
    )
    stub_client(tmp_path, monkeypatch, "agy", check_lock + streaming(AGY_STREAM))

    result = asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    assert result.ending is StepEnding.CLEAN
    assert probe.read_text() == "held"
    with (tmp_path / "home" / ".gemini" / "kinby-agy.lock").open("r+") as after:
        fcntl.flock(after, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_agy_takes_over_home_links_left_behind_by_an_idle_instance(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    calls = stub_client(tmp_path, monkeypatch, "agy", streaming(AGY_STREAM))
    gemini = tmp_path / "home" / ".gemini"
    other = tmp_path / "other" / "agy"
    gemini.mkdir(parents=True, exist_ok=True)
    for name in ("antigravity-cli", "config"):
        (other / name).mkdir(parents=True)
        (gemini / name).symlink_to(other / name)
    (gemini / "kinby-agy.lock").touch()

    result = asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    state = tmp_path / "workbench" / ".state" / "agy"
    assert result.ending is StepEnding.CLEAN
    assert (gemini / "antigravity-cli").readlink() == state / "antigravity-cli"
    assert (gemini / "config").readlink() == state / "config"
    assert len(recorded_calls(calls)) == 1


def _agy_failed(error: str) -> dict[str, object]:
    """The result agy streams for a run that ended in *error*, in conversation agy-2."""
    return {
        "event": "result",
        "result": {
            "conversation_id": "agy-2",
            "status": "ERROR",
            "response": "",
            "error": error,
            "num_turns": 1,
            "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0},
        },
    }


def test_an_agy_run_that_ends_in_an_error_fails_with_the_tail_of_what_it_said_why(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    error = "model does-not-exist is not recognized"
    stub_client(
        tmp_path,
        monkeypatch,
        "agy",
        streaming([_agy_failed(error)]) + f"sys.stderr.write('error: {error}\\n')\nsys.exit(1)",
    )

    result = asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    assert (result.ending, result.summary, result.session) == (
        StepEnding.FAILED,
        f"agy exited with code 1.\nerror: {error}",
        "agy-2",
    )
    assert result.usage is not None and result.usage.delegated_run is not None
    assert result.usage.delegated_run.outcome is DelegatedRunOutcome.FAILED


#: The form of an agy turn error, with the details of a quota error assumed: no subscription was
#: at hand to record a real one.
_AGY_QUOTA = (
    "agent executor error: generating and executing: Error 429, Message: You have exhausted "
    "your quota on this model., Status: RESOURCE_EXHAUSTED, Details: {details}"
)


@pytest.mark.parametrize(
    ("error", "ending", "resets_at"),
    [
        (
            _AGY_QUOTA.format(
                details="[map[@type:type.googleapis.com/google.rpc.ErrorInfo "
                "metadata:map[quotaResetTimeStamp:2030-01-01T12:00:00Z] reason:QUOTA_EXHAUSTED]]"
            ),
            StepEnding.LIMITED,
            datetime(2030, 1, 1, 12, tzinfo=UTC),
        ),
        (_AGY_QUOTA.format(details="[]"), StepEnding.FAILED, None),
    ],
    ids=["reset", "no-reset"],
)
def test_an_agy_step_out_of_quota_ends_limited_until_the_reset_its_error_names(
    tmp_path, monkeypatch, error, ending, resets_at
):
    workbench = _workbench(tmp_path, None)
    stub_client(tmp_path, monkeypatch, "agy", streaming([_agy_failed(error)]) + "sys.exit(1)")

    result = asyncio.run(workbench.run(_command(uuid4(), AGY_IMPLEMENT, PLAIN)))

    assert (result.ending, result.resets_at) == (ending, resets_at)


def test_an_agy_run_past_its_timeout_is_killed_with_what_it_started_and_keeps_what_it_streamed(
    tmp_path, monkeypatch
):
    workbench = _workbench(tmp_path, None)
    started = (
        "import subprocess\n"
        "subprocess.Popen([sys.executable, '-c',"
        ' \'import time; time.sleep(1.5); open("late", "w").close()\'],'
        " start_new_session=True)\n"
    )
    partial = streaming(AGY_STREAM[:4]) + "sys.stdout.flush()\ntime.sleep(10)"
    stub_client(tmp_path, monkeypatch, "agy", started + partial)
    run_id = uuid4()
    step = AGY_IMPLEMENT.model_copy(update={"timeout_seconds": 1})

    async def scenario() -> StepResult:
        result = await workbench.run(_command(run_id, step, PLAIN))
        await asyncio.sleep(1.5)
        return result

    result = asyncio.run(scenario())

    assert (result.ending, result.summary, result.session) == (
        StepEnding.TIMED_OUT,
        "Implemented issue 7.\nagy ran past its 1-second timeout and was killed.",
        "agy-1",
    )
    assert not (_run_folder(tmp_path, run_id) / "late").exists()
    assert _transcript(workbench, run_id).events == AGY_STREAM[:4]


def test_a_long_transcript_is_read_a_page_at_a_time(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    padded = [{"type": "assistant", "n": n, "text": "x" * 600_000} for n in range(3)]
    stub_client(tmp_path, monkeypatch, "claude", streaming(padded))
    run_id = uuid4()
    asyncio.run(workbench.run(_command(run_id, IMPLEMENT, PLAIN)))

    pages = [_transcript(workbench, run_id)]
    while (cursor := pages[-1].cursor) is not None:
        pages.append(_transcript(workbench, run_id, cursor))

    assert len(pages) > 1
    assert [event for page in pages for event in page.events] == padded


def test_an_event_too_large_for_a_page_reads_as_cut_with_its_size(tmp_path, monkeypatch):
    workbench = _workbench(tmp_path, None)
    huge = {"type": "user", "text": "x" * 5_000_000}
    stub_client(tmp_path, monkeypatch, "claude", streaming([huge, *CLAUDE_STREAM]))
    run_id = uuid4()
    asyncio.run(workbench.run(_command(run_id, IMPLEMENT, PLAIN)))

    first = _transcript(workbench, run_id)

    assert first.events[0] == {"type": "cut", "bytes": len(json.dumps(huge))}
    assert len(first.model_dump_json()) < 1024 * 1024
    assert first.events[1:] == CLAUDE_STREAM


SCAN = """\
from kinby.plugins.tools import tool


@tool(write=True)
def scan_issues(signal: dict[str, object]) -> list[dict[str, int]] | None:
    \"\"\"Find the issues the delivery labeled.\"\"\"
    body = signal.get("body")
    if not isinstance(body, dict):
        return None
    return [{"issue": number} for number in body["labeled"]]
"""


def test_an_intake_runs_the_factorys_tool_with_its_delivery_and_returns_its_work_items(tmp_path):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"tools/scan.py": SCAN})
    delivered = {"headers": {"x-github-event": "issues"}, "body": {"labeled": [12, 13]}}

    found = asyncio.run(
        workbench.intake(IntakeRunCommand(factory="tickets", call="scan_issues", signal=delivered))
    )
    scheduled = asyncio.run(
        workbench.intake(IntakeRunCommand(factory="tickets", call="scan_issues"))
    )

    assert found == IntakeRunResult(work_items=[{"issue": 12}, {"issue": 13}])
    assert scheduled == IntakeRunResult(work_items=[])


@pytest.mark.parametrize(
    ("call", "refusal"),
    [
        ("close_issue", 'Tool "close_issue" is not one of factory "tickets"\'s tools.'),
        ("scan_issues", "Tool \"scan_issues\" failed: KeyError: 'labeled'"),
    ],
    ids=["missing", "raises"],
)
def test_an_intake_whose_tool_is_missing_or_raises_fails_and_says_why(tmp_path, call, refusal):
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"tools/scan.py": SCAN})
    command = IntakeRunCommand(factory="tickets", call=call, signal={"body": {}})

    with pytest.raises(IntakeFailed) as failed:
        asyncio.run(workbench.intake(command))

    assert str(failed.value) == refusal
