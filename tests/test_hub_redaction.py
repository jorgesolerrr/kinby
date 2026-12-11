"""The hub's secret redaction: every secret the hub holds, from the moment it holds it, reads
[REDACTED] in the hub's logs, in the failures it records and in the container logs it returns
(ADR 0139)."""

import asyncio
import importlib
import logging
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID, uuid4

from kinby.cli import main as cli_entrypoint
from kinby.contracts import (
    BROWSER_VAULT_ADD,
    BROWSER_VAULT_EDIT,
    CHANNEL_CREATE,
    CHANNEL_TEST,
    CHANNEL_UPDATE,
    INSTANCE_CREATE,
    INSTANCE_LOGS,
    INSTANCE_SECRETS_SET,
    Channel,
    ChannelCreateCommand,
    ChannelTestCommand,
    ChannelUpdateCommand,
    ErrorEnvelope,
    InstanceCreateCommand,
    InstanceLogsCommand,
    InstanceLogsResult,
    InstanceSecretsSetCommand,
    LifecycleOperationResult,
    OperationState,
    SetupField,
    SetupFieldKind,
    SetupFieldType,
    SetupValue,
    VaultEntryAddCommand,
    VaultEntryEditCommand,
    VaultEntryListResult,
)
from kinby.core.contract_server import CONTROL_TOKEN_VARIABLE
from kinby.core.redaction import REDACTED, SecretRegistry
from kinby.hub import Hub, HubAccess, HubRegistry
from kinby.hub.channels import ChannelNotification, ChannelSetup, ChannelUser, SentRef
from kinby.hub.service import HubAlreadyRunning
from tests.test_hub import (
    FakeRuntime,
    created_instance,
    finished_operation,
    hub_at,
    hub_client,
    prepared,
)
from tests.test_hub_secret_methods import set_hub_secret

_HUB_SECRET = "hub-secret-value-1637"
_INSTANCE_SECRET = "instance-secret-value-1637"
_ROTATED_SECRET = "rotated-instance-secret-1637"
_VAULT_PASSWORD = "vault-password-value-1637"
_EDITED_PASSWORD = "edited-vault-password-1637"
#: The seed of RFC 6238's SHA-1 test vectors, "12345678901234567890" in base32.
_TOTP_SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
_CHANNEL_TOKEN = "channel-bot-token-1637"
_VENDOR_TOKEN = "ghp_" + "a" * 36

_TOKEN_FIELD = SetupField(
    name="token",
    label="Token",
    description="What the service knows the bot by.",
    kind=SetupFieldKind.SECRET,
    type=SetupFieldType.TEXT,
    required=True,
)


class _LeakyChannel:
    """A channel kind whose service refuses every send with an error that names its token, as
    a bot API's URL does."""

    setup = ChannelSetup(settings=(_TOKEN_FIELD,), pairs=False, message_limit=100)

    def __init__(self, settings: Mapping[str, SetupValue], paired_user: ChannelUser | None) -> None:
        self._token = settings["token"]

    async def send(self, notification: ChannelNotification) -> SentRef:
        raise ConnectionError(f"https://bots.example/bot{self._token}/send refused")


_ROOM_FIELD = SetupField(
    name="room",
    label="Room",
    description="Where the service posts.",
    kind=SetupFieldKind.CONFIG,
    type=SetupFieldType.TEXT,
    required=False,
    default="general",
)


class _RegisteringChannel(_LeakyChannel):
    """A channel kind the hub registers with its service, which refuses the route once
    `refuses` is set with an error that names the token, as a bot API's URL does."""

    setup = ChannelSetup(settings=(_TOKEN_FIELD, _ROOM_FIELD), pairs=False, message_limit=100)
    refuses = False

    async def register(self, route: str) -> None:
        if self.refuses:
            raise ConnectionError(f"https://bots.example/bot{self._token}/setWebhook refused")


def _hub(directory: Path, runtime: FakeRuntime | None = None) -> Hub:
    return hub_at(
        directory,
        runtime=runtime,
        channel_kinds={"leaky": _LeakyChannel, "registering": _RegisteringChannel},
        public_url="https://kinby.example",
    )


async def _held_everywhere(hub: Hub) -> tuple[UUID, str]:
    """Give the hub a secret of every kind it holds but the access tokens: the instance created
    and its control token."""
    client = hub_client(hub)
    created = await created_instance(client, secrets={"SERVICE_TOKEN": _INSTANCE_SECRET})
    assert (await set_hub_secret(client, "shared", _HUB_SECRET)).state is OperationState.SUCCEEDED
    added = await client.call(
        BROWSER_VAULT_ADD,
        VaultEntryAddCommand.model_validate(
            {
                "instance_id": created.instance_id,
                "name": "Bank",
                "site": "https://bank.example/login",
                "username": "alice@example.com",
                "password": _VAULT_PASSWORD,
                "totp_seed": _TOTP_SEED,
            }
        ),
    )
    assert isinstance(added, VaultEntryListResult), added
    channel = await client.call(
        CHANNEL_CREATE,
        ChannelCreateCommand(name="bot", kind="leaky", secrets={"token": _CHANNEL_TOKEN}),
    )
    assert isinstance(channel, Channel), channel
    control_token = hub.instance_secrets.values(created.instance_id)[CONTROL_TOKEN_VARIABLE]
    return created.instance_id, control_token


def test_each_secret_the_hub_is_given_reads_redacted_from_then_on(tmp_path):
    async def scenario() -> None:
        hub = _hub(tmp_path / "hub")
        assert hub.redaction.scrub(_HUB_SECRET) == _HUB_SECRET
        instance_id, control_token = await _held_everywhere(hub)
        client = hub_client(hub)

        for secret in (
            _INSTANCE_SECRET,
            control_token,
            _HUB_SECRET,
            _VAULT_PASSWORD,
            _TOTP_SEED,
            _CHANNEL_TOKEN,
        ):
            assert hub.redaction.scrub(f"saw {secret}") == f"saw {REDACTED}", secret

        assert hub.redaction.scrub(_ROTATED_SECRET) == _ROTATED_SECRET
        rotated = await client.call(
            INSTANCE_SECRETS_SET,
            InstanceSecretsSetCommand(
                instance_id=instance_id, secrets={"SERVICE_TOKEN": _ROTATED_SECRET}
            ),
        )
        assert isinstance(rotated, LifecycleOperationResult), rotated
        assert (await finished_operation(client, rotated)).state is OperationState.SUCCEEDED
        edited = await client.call(
            BROWSER_VAULT_EDIT,
            VaultEntryEditCommand.model_validate(
                {"instance_id": instance_id, "name": "Bank", "password": _EDITED_PASSWORD}
            ),
        )
        assert isinstance(edited, VaultEntryListResult), edited

        assert hub.redaction.scrub(_ROTATED_SECRET) == REDACTED
        assert hub.redaction.scrub(_EDITED_PASSWORD) == REDACTED
        assert hub.redaction.scrub("alice@example.com") == "alice@example.com"

    asyncio.run(scenario())


def test_a_hub_reopened_on_its_directory_redacts_every_secret_it_holds(tmp_path):
    async def scenario() -> str:
        hub = _hub(tmp_path / "hub")
        _, control_token = await _held_everywhere(hub)
        hub.close()
        return control_token

    control_token = asyncio.run(scenario())
    reopened = _hub(tmp_path / "hub")

    for secret in (
        _INSTANCE_SECRET,
        control_token,
        _HUB_SECRET,
        _VAULT_PASSWORD,
        _TOTP_SEED,
        _CHANNEL_TOKEN,
    ):
        assert reopened.redaction.scrub(secret) == REDACTED, secret


def test_the_access_and_update_tokens_read_redacted_once_issued_rotated_or_presented(tmp_path):
    hub = _hub(tmp_path / "hub")

    issued = hub.access.issue()
    update = hub.access.rotate_update_token()
    rotated = hub.access.rotate()
    # `kinby hub token` rotates from another process: this hub learns the token when it is used.
    elsewhere = HubAccess(HubRegistry(hub.directory), SecretRegistry()).rotate()
    unknown = "not-the-access-token"
    before = hub.redaction.scrub(elsewhere)
    assert hub.access.bearer_scopes(elsewhere) is not None
    assert hub.access.bearer_scopes(unknown) is None

    assert issued is not None
    for token in (issued, update, rotated, elsewhere):
        assert hub.redaction.scrub(token) == REDACTED, token
    assert before == elsewhere
    assert hub.redaction.scrub(unknown) == unknown


def test_a_failed_operation_records_its_detail_redacted_of_every_secret_the_hub_holds(tmp_path):
    async def scenario() -> str:
        runtime = FakeRuntime()
        hub = _hub(tmp_path / "hub", runtime)
        client = hub_client(hub)
        await set_hub_secret(client, "shared", _HUB_SECRET)
        await prepared(client)
        runtime.create_failure = RuntimeError(
            f"refused {_HUB_SECRET} {_INSTANCE_SECRET} {_VENDOR_TOKEN}"
        )
        accepted = await client.call(
            INSTANCE_CREATE,
            InstanceCreateCommand(
                manifest_id="alice",
                model="openai:gpt-5",
                secrets={"api_key": "sk-test", "SUBMITTED_TOKEN": _INSTANCE_SECRET},
            ),
        )
        assert isinstance(accepted, LifecycleOperationResult), accepted
        failed = await finished_operation(client, accepted)
        assert failed.state is OperationState.FAILED
        return failed.model_dump_json()

    recorded = asyncio.run(scenario())

    assert _HUB_SECRET not in recorded
    assert _INSTANCE_SECRET not in recorded
    assert f"refused {REDACTED} {REDACTED} {REDACTED}" in recorded


def test_a_channels_failed_send_is_recorded_redacted(tmp_path):
    async def scenario() -> Channel:
        hub = _hub(tmp_path / "hub")
        client = hub_client(hub)
        channel = await client.call(
            CHANNEL_CREATE,
            ChannelCreateCommand(name="bot", kind="leaky", secrets={"token": _CHANNEL_TOKEN}),
        )
        assert isinstance(channel, Channel), channel
        tested = await client.call(CHANNEL_TEST, ChannelTestCommand(channel_id=channel.channel_id))
        assert isinstance(tested, Channel), tested
        return tested

    tested = asyncio.run(scenario())

    assert tested.last_failure is not None
    assert tested.last_failure.error == f"https://bots.example/bot{REDACTED}/send refused"


def test_container_logs_read_redacted_of_every_secret_the_hub_holds(tmp_path):
    async def scenario() -> InstanceLogsResult:
        runtime = FakeRuntime()
        hub = _hub(tmp_path / "hub", runtime)
        instance_id, _ = await _held_everywhere(hub)
        runtime.log_output = (
            f"{_INSTANCE_SECRET} {_HUB_SECRET} {_VAULT_PASSWORD} {_CHANNEL_TOKEN} {_VENDOR_TOKEN}\n"
        ).encode()
        logs = await hub_client(hub).call(
            INSTANCE_LOGS, InstanceLogsCommand(instance_id=instance_id)
        )
        assert isinstance(logs, InstanceLogsResult), logs
        return logs

    logs = asyncio.run(scenario())

    assert logs.text == " ".join([REDACTED] * 5) + "\n"


def test_kinby_hub_logs_read_redacted_of_the_hubs_secrets(tmp_path, monkeypatch, capsys):
    def build_docker_hub(*args: object, redaction: SecretRegistry, **options: object) -> Hub:
        redaction.register(_HUB_SECRET)
        logger = logging.getLogger("kinby.hub.test_redaction")
        logger.warning("argument %s", _HUB_SECRET)
        try:
            raise RuntimeError(f"boom {_VENDOR_TOKEN}")
        except RuntimeError:
            logger.exception("failed")
        raise HubAlreadyRunning("stop here")

    monkeypatch.setattr(importlib.import_module("kinby.hub"), "build_docker_hub", build_docker_hub)

    code = cli_entrypoint(["hub", str(tmp_path / "hub")])

    err = capsys.readouterr().err
    assert code == 1
    assert _HUB_SECRET not in err
    assert _VENDOR_TOKEN not in err
    assert f"argument {REDACTED}" in err
    assert f"RuntimeError: boom {REDACTED}" in err


def test_an_unreadable_vault_or_sign_in_file_leaves_the_hub_starting_and_names_the_file(
    tmp_path, caplog
):
    async def scenario() -> UUID:
        hub = _hub(tmp_path / "hub")
        instance_id, _ = await _held_everywhere(hub)
        hub.close()
        return instance_id

    asyncio.run(scenario())
    vault = tmp_path / "hub" / "vault" / f"{uuid4()}.vault"
    vault.write_text("damaged", encoding="utf-8")
    sign_ins = tmp_path / "hub" / "mcp-sign-ins"
    sign_ins.mkdir(exist_ok=True)
    (sign_ins / f"{uuid4()}.mcp-sign-ins").write_text("damaged", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="kinby.hub"):
        reopened = _hub(tmp_path / "hub")

    assert reopened.redaction.scrub(_VAULT_PASSWORD) == REDACTED
    assert str(vault) in caplog.text
    assert f"{sign_ins}/" in caplog.text


def test_a_channel_route_its_service_refuses_names_no_token(tmp_path, monkeypatch):
    async def scenario() -> tuple[ErrorEnvelope, ErrorEnvelope]:
        client = hub_client(_hub(tmp_path / "hub"))
        channel = await client.call(
            CHANNEL_CREATE,
            ChannelCreateCommand(name="bot", kind="registering", secrets={"token": _CHANNEL_TOKEN}),
        )
        assert isinstance(channel, Channel), channel
        monkeypatch.setattr(_RegisteringChannel, "refuses", True)
        # The stored token builds the kind when only a setting changes.
        updated = await client.call(
            CHANNEL_UPDATE,
            ChannelUpdateCommand(channel_id=channel.channel_id, settings={"room": "ops"}),
        )
        created = await client.call(
            CHANNEL_CREATE,
            ChannelCreateCommand(
                name="other", kind="registering", secrets={"token": _ROTATED_SECRET}
            ),
        )
        assert isinstance(updated, ErrorEnvelope), updated
        assert isinstance(created, ErrorEnvelope), created
        return updated, created

    updated, created = asyncio.run(scenario())

    assert updated.fields == {
        "kind": f"The service refused the channel's route: "
        f"https://bots.example/bot{REDACTED}/setWebhook refused"
    }
    assert created.fields == {
        "kind": f"The service refused the channel's route: "
        f"https://bots.example/bot{REDACTED}/setWebhook refused"
    }
