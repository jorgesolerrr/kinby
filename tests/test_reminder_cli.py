import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from kinby.cli import main
from kinby.instance import load_instance
from tests.test_reminders import in_zone
from tests.test_routines import instance_at
from tests.test_scheduler import FakeClock, runtime

NOW = datetime(2026, 11, 28, 9, tzinfo=UTC)
HEADER = "id\tdue\tstatus\tthread\toutcome\ttitle\n"


def kinby(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv), now=lambda: NOW)
    output = capsys.readouterr()
    return code, output.out, output.err


def create(capsys: pytest.CaptureFixture[str], instance: Path, *options: str) -> str:
    code, out, err = kinby(
        capsys, "reminder", "create", "Check the deploy.", "--instance", str(instance), *options
    )
    assert (code, err) == (0, ""), err
    return out.splitlines()[0].removeprefix("id: ")


def listed(capsys: pytest.CaptureFixture[str], instance: Path, *options: str) -> str:
    code, out, err = kinby(capsys, "reminder", "list", "--instance", str(instance), *options)
    assert (code, err) == (0, ""), err
    return out


def test_a_created_reminder_prints_its_due_time_and_lists_as_pending(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance_at(tmp_path)

    code, out, err = kinby(
        capsys,
        "reminder",
        "create",
        "Ask if Ana replied.",
        "--at",
        "2026-11-29T13:30",
        "--timezone",
        "Europe/Madrid",
        "--title",
        "Ana",
        "--instance",
        str(tmp_path),
    )

    assert (code, err) == (0, "")
    reminder_id = out.splitlines()[0].removeprefix("id: ")
    assert out == f"id: {reminder_id}\ndue: 2026-11-29T13:30:00+01:00 Europe/Madrid\n"
    assert listed(capsys, tmp_path) == (
        f"{HEADER}{reminder_id}\t2026-11-29T13:30:00+01:00 Europe/Madrid\tpending\t"
        "new thread\tnone\tAna\n"
    )


def test_a_reminder_created_for_a_thread_lists_it_under_its_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    in_zone(tmp_path, "Europe/Madrid")
    code, out, _ = kinby(capsys, "thread", "create", "--instance", str(tmp_path))
    assert code == 0
    thread_id = out.splitlines()[0].removeprefix("id: ")

    reminder_id = create(capsys, tmp_path, "--delay", "2h", "--thread", thread_id)

    assert listed(capsys, tmp_path) == (
        f"{HEADER}{reminder_id}\t2026-11-28T12:00:00+01:00 Europe/Madrid\tpending\t"
        f"{thread_id}\tnone\tCheck the deploy.\n"
    )


def test_an_update_reschedules_and_edits_a_pending_reminder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance_at(tmp_path)
    reminder_id = create(capsys, tmp_path, "--delay", "2h")

    code, out, err = kinby(
        capsys,
        "reminder",
        "update",
        reminder_id,
        "--delay",
        "30m",
        "--timezone",
        "Europe/Madrid",
        "--prompt",
        "Check the rollout.",
        "--title",
        "Rollout",
        "--instance",
        str(tmp_path),
    )

    assert (code, err) == (0, "")
    assert out == f"id: {reminder_id}\ndue: 2026-11-28T10:30:00+01:00 Europe/Madrid\n"
    assert listed(capsys, tmp_path) == (
        f"{HEADER}{reminder_id}\t2026-11-28T10:30:00+01:00 Europe/Madrid\tpending\t"
        "new thread\tnone\tRollout\n"
    )


def test_a_cancelled_reminder_lists_only_with_all(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance_at(tmp_path)
    reminder_id = create(capsys, tmp_path, "--delay", "2h")

    code, out, err = kinby(capsys, "reminder", "cancel", reminder_id, "--instance", str(tmp_path))

    assert (code, out, err) == (0, f"cancelled {reminder_id}\n", "")
    assert listed(capsys, tmp_path) == HEADER
    closed = (
        f"{HEADER}{reminder_id}\t2026-11-28T11:00:00+00:00 UTC\tcancelled\tnew thread\tnone\t"
        "Check the deploy.\n"
    )
    assert listed(capsys, tmp_path, "--all") == closed
    assert listed(capsys, tmp_path, "--include-closed") == closed


def test_a_fired_reminder_lists_the_thread_it_woke_and_how_its_turn_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance_at(tmp_path)
    with (tmp_path / "kinby.toml").open("a") as manifest:
        manifest.write('[memory]\nrecap = "off"\n')
    instance = load_instance(tmp_path)
    reminder_id = create(capsys, tmp_path, "--delay", "5m", "--title", "Deploy")
    fired_at = NOW + timedelta(minutes=5)

    async def fire() -> None:
        dispatcher = runtime(instance, FakeClock(fired_at))
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

    asyncio.run(fire())
    code, out, _ = kinby(capsys, "thread", "list", "--instance", str(tmp_path))
    assert code == 0
    thread_id = out.split("\t")[0]

    assert listed(capsys, tmp_path, "--all") == (
        f"{HEADER}{reminder_id}\t2026-11-28T09:05:00+00:00 UTC\tfired\t{thread_id}\t"
        f"completed {fired_at.isoformat()}\tDeploy\n"
    )


@pytest.mark.parametrize(
    "options,message",
    [
        (("--delay", "0m"), 'The delay "0m" is no time at all.'),
        (("--at", "2026-11-28T08:00:00Z"), "is not after the current time"),
        (
            ("--at", "2027-03-28T02:30", "--timezone", "Europe/Madrid"),
            "does not exist in Europe/Madrid",
        ),
        (("--delay", "2h", "--timezone", "Mars/Olympus"), '"Mars/Olympus" is no IANA time zone.'),
        (("--delay", "2h", "--thread", str(uuid4())), "was not found"),
    ],
)
def test_a_refused_create_prints_why_to_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], options: tuple[str, ...], message: str
) -> None:
    instance_at(tmp_path)

    code, out, err = kinby(
        capsys, "reminder", "create", "Check.", "--instance", str(tmp_path), *options
    )

    assert (code, out) == (1, "")
    assert message in err
    assert listed(capsys, tmp_path, "--all") == HEADER


@pytest.mark.parametrize(
    "command,options,message",
    [
        ("update", ("--title", "Rollout"), "is cancelled, so it can no longer change"),
        ("cancel", (), "is cancelled, so it can no longer change"),
        ("update", ("--timezone", "Europe/Madrid"), "A timezone changes only with a new delay"),
    ],
)
def test_a_refused_change_prints_why_to_stderr(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    options: tuple[str, ...],
    message: str,
) -> None:
    instance_at(tmp_path)
    reminder_id = create(capsys, tmp_path, "--delay", "2h")
    assert kinby(capsys, "reminder", "cancel", reminder_id, "--instance", str(tmp_path))[0] == 0

    code, out, err = kinby(
        capsys, "reminder", command, reminder_id, "--instance", str(tmp_path), *options
    )

    assert (code, out) == (1, "")
    assert message in err


@pytest.mark.parametrize("command", [("update", "--title", "Rollout"), ("cancel",)])
def test_an_unknown_reminder_is_named_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: tuple[str, ...]
) -> None:
    instance_at(tmp_path)
    reminder_id = uuid4()
    name, *options = command

    code, out, err = kinby(
        capsys, "reminder", name, str(reminder_id), "--instance", str(tmp_path), *options
    )

    assert (code, out) == (1, "")
    assert err == f'NOT_FOUND: Reminder "{reminder_id}" was not found.\n'
