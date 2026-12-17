import logging
import sqlite3
from importlib import import_module
from pathlib import Path
from uuid import UUID

import pytest

from kinby.cli import main
from kinby.contracts import HUB_SCOPES, UPDATE_SCOPES, AccessToken
from kinby.core.redaction import SecretRegistry
from kinby.hub import (
    HubAccess,
    HubRegistry,
    LifecycleRecovery,
    RecoveredInstance,
    RecoveredState,
)
from kinby.hub.docker import ContainerLimits, ResourceLimits
from kinby.instance import Serve


def test_kinby_version_prints_the_package_version(capsys):
    exit_code = main(["--version"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "0.1.0" in captured.out


@pytest.mark.parametrize("command", ["repl", "serve"])
def test_verbose_commands_enable_debug_logging(tmp_path, capsys, command):
    exit_code = main([command, "--verbose", "--instance", str(tmp_path / "missing")])
    logging.getLogger("kinby.test").debug("debug logging enabled")

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "DEBUG kinby.test debug logging enabled" in captured.err.splitlines()


def test_hub_command_passes_explicit_docker_host_mapping(tmp_path, monkeypatch):
    cli_module = import_module("kinby.cli.main")
    received: list[tuple[Path, Path, Path, str]] = []

    async def run_hub(
        directory: Path,
        source: Path,
        docker_host_directory: Path,
        network: str,
        listen: Serve,
        web_app: Path | None,
        private_url: str,
        public_url: str | None,
        *browser: object,
    ) -> int:
        received.append((directory, source, docker_host_directory, network))
        return 0

    monkeypatch.setattr(cli_module, "_run_hub", run_hub)
    hub = tmp_path / "hub"
    source = tmp_path / "source"
    host = Path("/srv/kinby")

    exit_code = main(
        [
            "hub",
            str(hub),
            "--source",
            str(source),
            "--docker-host-directory",
            str(host),
            "--network",
            "private-network",
        ]
    )

    assert exit_code == 0
    assert received == [(hub, source, host, "private-network")]


def test_hub_command_carries_its_listen_address_web_app_urls_and_browser_service(
    tmp_path, monkeypatch
):
    cli_module = import_module("kinby.cli.main")
    received: list[tuple[Serve, Path | None, str, str | None, str | None, str, int]] = []

    async def run_hub(
        directory: Path,
        source: Path,
        docker_host_directory: Path,
        network: str,
        listen: Serve,
        web_app: Path | None,
        private_url: str,
        public_url: str | None,
        browser_image: str | None,
        browser_network: str,
        browser_cap: int,
        limits: ResourceLimits,
    ) -> int:
        received.append(
            (listen, web_app, private_url, public_url, browser_image, browser_network, browser_cap)
        )
        return 0

    monkeypatch.setattr(cli_module, "_run_hub", run_hub)
    app = tmp_path / "app"

    exit_code = main(
        [
            "hub",
            str(tmp_path / "hub"),
            "--listen",
            "127.0.0.1:9000",
            "--web-app",
            str(app),
            "--private-url",
            "http://kinby-hub:9000",
            "--public-url",
            "https://kinby.example",
            "--browser-image",
            "kinby-hub",
            "--browser-network",
            "browsers",
            "--browser-cap",
            "2",
        ]
    )
    defaults = main(["hub", str(tmp_path / "hub")])

    assert (exit_code, defaults) == (0, 0)
    assert received == [
        (
            Serve("127.0.0.1", 9000),
            app,
            "http://kinby-hub:9000",
            "https://kinby.example",
            "kinby-hub",
            "browsers",
            2,
        ),
        (Serve("0.0.0.0", 8080), None, "http://hub:8080", None, None, "kinby_browser", 3),
    ]


def hub_limits(monkeypatch, arguments: list[str]) -> ResourceLimits:
    """The container limits `kinby hub` would start its hub under."""
    cli_module = import_module("kinby.cli.main")
    received: list[ResourceLimits] = []

    async def run_hub(*arguments: object) -> int:
        limits = arguments[-1]
        assert isinstance(limits, ResourceLimits)
        received.append(limits)
        return 0

    monkeypatch.setattr(cli_module, "_run_hub", run_hub)
    assert main(["hub", "/hub", *arguments]) == 0
    return received[0]


def test_a_hub_starts_under_the_built_in_container_limits(monkeypatch):
    assert hub_limits(monkeypatch, []) == ResourceLimits(
        instance=ContainerLimits(memory="2g", pids=256),
        workbench=ContainerLimits(memory="4g", pids=512),
        browser=ContainerLimits(memory="3g", pids=512),
        setup=ContainerLimits(memory="1g", pids=128),
    )


def test_hub_flags_and_environment_override_each_container_kinds_limits(monkeypatch):
    monkeypatch.setenv("KINBY_HUB_INSTANCE_MEMORY", "1g")
    monkeypatch.setenv("KINBY_HUB_WORKBENCH_PIDS", "2048")
    monkeypatch.setenv("KINBY_HUB_BROWSER_MEMORY", "2g")

    limits = hub_limits(
        monkeypatch,
        [
            "--instance-pids",
            "128",
            "--workbench-memory",
            "8G",
            "--browser-memory",
            "1536m",
            "--setup-memory",
            "512m",
            "--setup-pids",
            "64",
        ],
    )

    # A flag wins over its environment variable, which wins over the built-in limit.
    assert limits == ResourceLimits(
        instance=ContainerLimits(memory="1g", pids=128),
        workbench=ContainerLimits(memory="8G", pids=2048),
        browser=ContainerLimits(memory="1536m", pids=512),
        setup=ContainerLimits(memory="512m", pids=64),
    )


@pytest.mark.parametrize(
    ("arguments", "environment"),
    [
        (["--instance-memory", "lots"], {}),
        (["--workbench-memory", "0g"], {}),
        (["--browser-memory", "2t"], {}),
        (["--setup-pids", "0"], {}),
        (["--instance-pids", "-1"], {}),
        ([], {"KINBY_HUB_WORKBENCH_PIDS": "many"}),
        ([], {"KINBY_HUB_SETUP_MEMORY": "1.5g"}),
    ],
)
def test_a_hub_refuses_a_container_limit_docker_could_not_apply(
    monkeypatch, capsys, arguments, environment
):
    cli_module = import_module("kinby.cli.main")

    async def run_hub(*arguments: object) -> int:
        raise AssertionError("the hub started")

    monkeypatch.setattr(cli_module, "_run_hub", run_hub)
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)

    with pytest.raises(SystemExit) as exited:
        main(["hub", "/hub", *arguments])

    assert exited.value.code == 2
    assert "limit" in capsys.readouterr().err


def test_a_starting_hub_reports_what_lifecycle_recovery_found(capsys):
    cli_module = import_module("kinby.cli.main")
    instance_id = UUID("11111111-1111-1111-1111-111111111111")

    cli_module._announce_recovery(
        LifecycleRecovery(
            instances=(
                RecoveredInstance(
                    instance_id=instance_id,
                    state=RecoveredState.MISSING,
                    detail="The container is gone. Recreate it to bring it back.",
                ),
            ),
            unknown_containers=("a-stranger",),
        )
    )

    printed = capsys.readouterr().out.splitlines()
    assert printed == [
        f"recovered: {instance_id} missing: The container is gone. Recreate it to bring it back.",
        "unowned container: a-stranger",
    ]


def test_hub_update_token_rotate_issues_a_token_that_only_runs_updates(tmp_path, capsys):
    directory = tmp_path / "hub"
    access = HubAccess(HubRegistry(directory), SecretRegistry())
    token = access.issue()
    assert token is not None

    issued = main(["hub", str(directory), "update-token", "rotate"])
    first = capsys.readouterr().out.strip().splitlines()[-1].split()[-1]
    rotated = main(["hub", str(directory), "update-token", "rotate"])
    second = capsys.readouterr().out.strip().splitlines()[-1].split()[-1]

    assert issued == rotated == 0
    assert access.bearer_scopes(first) is None
    assert access.bearer_scopes(second) == UPDATE_SCOPES
    assert access.bearer_scopes(token) == HUB_SCOPES


def test_hub_token_rotate_replaces_the_token_and_ends_sessions(tmp_path, capsys):
    directory = tmp_path / "hub"
    access = HubAccess(HubRegistry(directory), SecretRegistry())
    first = access.issue()
    assert first is not None
    session = access.login(first)
    assert session is not None

    exit_code = main(["hub", str(directory), "token", "rotate"])

    printed = capsys.readouterr().out.strip().splitlines()[-1]
    assert exit_code == 0
    assert printed != first
    assert access.accepts(first) is False
    assert access.accepts(AccessToken(printed.split()[-1])) is True
    assert access.session_open(session) is False


_NEWER_REVISION = (
    "registry.sqlite is at revision 9999, which this kinby does not know. A newer kinby may have "
    "upgraded it: run that one, or restore a backup.\n"
)


def _upgraded_by_a_newer_kinby(directory: Path) -> None:
    HubRegistry(directory).close()
    with sqlite3.connect(directory / "registry.sqlite") as connection:
        connection.execute("UPDATE alembic_version SET version_num = '9999'")


def test_a_hub_refuses_to_start_on_a_registry_a_newer_kinby_upgraded(tmp_path, capsys):
    directory = tmp_path / "hub"
    _upgraded_by_a_newer_kinby(directory)

    refused = main(["hub", str(directory)])

    assert refused == 1
    assert capsys.readouterr().err == f"Unable to start the Docker-backed hub: {_NEWER_REVISION}"


@pytest.mark.parametrize(
    "command",
    [
        ["token", "rotate"],
        ["update-token", "rotate"],
        ["signals", "00000000-0000-0000-0000-000000000001"],
    ],
)
def test_a_hub_command_refuses_a_registry_a_newer_kinby_upgraded(tmp_path, capsys, command):
    directory = tmp_path / "hub"
    _upgraded_by_a_newer_kinby(directory)

    refused = main(["hub", str(directory), *command])

    assert refused == 1
    assert capsys.readouterr() == ("", _NEWER_REVISION)
