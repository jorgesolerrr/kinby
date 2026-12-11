"""The hub carries an instance's calls to its remote MCP servers under a route token, with the
credentials only the hub holds: a sign-in's access token, or the secrets the server's headers
name (ADR 0139)."""

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import aiohttp
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.types import TextContent

from kinby.cli.client import ContractClient
from kinby.contracts import (
    INSTANCE_RECREATE,
    ErrorCode,
    InstanceRecreateCommand,
    LifecycleOperationResult,
    LoginState,
    McpServerChoice,
    McpSignInSetup,
    OperationState,
    Scope,
)
from kinby.core.errors import McpSignInUnreachable
from kinby.hub import Hub, mcp_sign_in_flow
from kinby.instance import Serve
from kinby.instance.layout import MANIFEST_NAME
from tests.mcp_oauth_server import OAuthMcpServer
from tests.test_hub import (
    FakeControl,
    FakeRuntime,
    finished_operation,
    hub_at,
    hub_client,
    started_instance,
)
from tests.test_hub_home_reads import answers, error_code, result_of
from tests.test_hub_mcp_sign_ins import (
    _Clock,
    _library_server,
    _pick,
    _picked,
    _sign_ins,
    _signed_in,
)
from tests.test_hub_routing import control_token
from tests.test_hub_server import free_port, served, url


def proxying_hub(tmp_path: Path, **options) -> tuple[Hub, int]:
    """A hub whose instances reach it on the port it returns, which it serves on."""
    port = free_port()
    hub = hub_at(
        tmp_path / "hub",
        control=FakeControl(),
        private_url=f"http://127.0.0.1:{port}",
        **options,
    )
    return hub, port


async def route(
    hub: Hub, address: Serve, instance_id: UUID, server: str = "cockpit"
) -> dict[str, object]:
    """Ask the instance's hub route for its route to *server*."""
    (answer,) = await answers(
        url(address, f"/instances/{instance_id}/hub"),
        control_token(hub, str(instance_id)),
        ("mcp.route", {"server": server}),
    )
    return answer


def routed(answer: dict[str, object]) -> tuple[str, str]:
    """The route's URL and token."""
    given = result_of(answer)
    assert isinstance(given["url"], str)
    assert isinstance(given["token"], str)
    return given["url"], given["token"]


async def called(proxy: str, token: str, tool: str, **arguments: object) -> str:
    """Call *tool* through the hub's route at *proxy* with *token*, as an instance's MCP client
    does, and return its text."""
    http_client = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http_client, Client(streamable_http_client(proxy, http_client=http_client)) as mcp:
        result = await mcp.call_tool(tool, arguments)
    [block] = result.content
    assert isinstance(block, TextContent)
    return block.text


async def status(proxy: str, authorization: str | None) -> int:
    """What the hub answers an MCP initialize posted to *proxy* with *authorization*."""
    headers = {"Accept": "application/json, text/event-stream"}
    if authorization is not None:
        headers["Authorization"] = authorization
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    async with (
        aiohttp.ClientSession() as session,
        session.post(proxy, json=initialize, headers=headers) as answer,
    ):
        await answer.read()
        return answer.status


def test_a_signed_in_server_is_called_through_the_hubs_route_with_the_hubs_access_token(
    tmp_path, oauth_server: OAuthMcpServer
):
    async def scenario() -> None:
        hub, port = proxying_hub(tmp_path)
        instance_id = await _picked(hub, {"url": oauth_server.url})
        async with served(hub, port=port) as address:
            await _signed_in(hub, instance_id, address)
            proxy, token = routed(await route(hub, address, instance_id))

            looked = await called(proxy, token, "look", text="hi")

        assert Scope.MCP_ROUTE in hub.instance_scopes(instance_id)
        assert proxy == url(address, f"/instances/{instance_id}/mcp/cockpit")
        assert token not in oauth_server.tokens()
        assert looked == "looked: hi"

    asyncio.run(scenario())


def test_the_route_refuses_a_call_without_its_token_or_with_another_or_an_expired_one(
    tmp_path, oauth_server: OAuthMcpServer
):
    async def scenario() -> None:
        clock = _Clock()
        hub, port = proxying_hub(tmp_path, clock=clock)
        alice = await _picked(hub, {"url": oauth_server.url})
        client = hub_client(hub)
        bob = (await _started(client, hub, "bob")).instance_id
        await _pick(client, bob, McpServerChoice(name="cockpit"))
        async with served(hub, port=port) as address:
            await _signed_in(hub, alice, address)
            await _signed_in(hub, bob, address)
            proxy, token = routed(await route(hub, address, alice))
            _, bobs = routed(await route(hub, address, bob))
            other = url(address, f"/instances/{alice}/mcp/other")

            missing = await status(proxy, None)
            invalid = await status(proxy, "Bearer not-a-route-token")
            forged = await status(proxy, f"Bearer {token[:-1]}{'0' if token[-1] != '0' else '1'}")
            another_instance = await status(proxy, f"Bearer {bobs}")
            another_server = await status(other, f"Bearer {token}")
            accepted = await status(proxy, f"Bearer {token}")
            clock.now += timedelta(minutes=16)
            expired = await status(proxy, f"Bearer {token}")

        assert (missing, invalid, forged, expired) == (401, 401, 401, 401)
        assert (another_instance, another_server) == (403, 403)
        assert accepted == 200

    asyncio.run(scenario())


def test_the_hub_renews_a_token_the_server_stops_accepting_and_carries_the_call_on(
    tmp_path, oauth_server: OAuthMcpServer
):
    async def scenario() -> None:
        hub, port = proxying_hub(tmp_path)
        instance_id = await _picked(hub, {"url": oauth_server.url})
        async with served(hub, port=port) as address:
            await _signed_in(hub, instance_id, address)
            proxy, token = routed(await route(hub, address, instance_id))
            before = set(oauth_server.tokens())
            oauth_server.expire()

            looked = await called(proxy, token, "look", text="hi")

        assert looked == "looked: hi"
        assert set(oauth_server.tokens()) - before
        assert await _sign_ins(hub, instance_id) == [
            McpSignInSetup(server="cockpit", state=LoginState.SIGNED_IN)
        ]

    asyncio.run(scenario())


def test_a_sign_in_the_server_revoked_turns_pending_and_the_route_answers_401(
    tmp_path, oauth_server: OAuthMcpServer
):
    async def scenario() -> None:
        hub, port = proxying_hub(tmp_path)
        instance_id = await _picked(hub, {"url": oauth_server.url})
        async with served(hub, port=port) as address:
            await _signed_in(hub, instance_id, address)
            proxy, token = routed(await route(hub, address, instance_id))
            oauth_server.revoke()

            refused = await status(proxy, f"Bearer {token}")
            again = await route(hub, address, instance_id)

        assert refused == 401
        assert error_code(again) == ErrorCode.MCP_SIGN_IN_PENDING
        assert await _sign_ins(hub, instance_id) == [
            McpSignInSetup(server="cockpit", state=LoginState.PENDING)
        ]

    asyncio.run(scenario())


def test_the_route_to_a_server_never_signed_in_or_not_picked_is_refused(
    tmp_path, oauth_server: OAuthMcpServer
):
    async def scenario() -> None:
        hub, port = proxying_hub(tmp_path)
        instance_id = await _picked(hub, {"url": oauth_server.url})
        async with served(hub, port=port) as address:
            pending = await route(hub, address, instance_id)
            unpicked = await route(hub, address, instance_id, "other")

        assert error_code(pending) == ErrorCode.MCP_SIGN_IN_PENDING
        assert error_code(unpicked) == ErrorCode.NOT_FOUND

    asyncio.run(scenario())


def _echo(hub: Hub) -> None:
    """Put the echo server reached over HTTP in the library as echo, its port and token named by
    variables, beside a fixed header."""
    _library_server(
        hub,
        "echo",
        {
            "url": "http://127.0.0.1:${ECHO_PORT}/mcp",
            "headers": {"Authorization": "Bearer ${ECHO_TOKEN}", "X-Cockpit-Agent": "kinby"},
        },
    )


async def _started(
    client: ContractClient, hub: Hub, name: str, **secrets: str
) -> LifecycleOperationResult:
    return await started_instance(client, hub, name=name, secrets=secrets or None)


def test_a_servers_headers_are_filled_from_the_secrets_the_hub_holds(tmp_path, echo_port: int):
    async def scenario() -> dict[str, str]:
        hub, port = proxying_hub(tmp_path)
        client = hub_client(hub)
        created = await _started(client, hub, "alice", ECHO_PORT=str(echo_port), ECHO_TOKEN="s3")
        _echo(hub)
        await _pick(client, created.instance_id, McpServerChoice(name="echo"))
        async with served(hub, port=port) as address:
            proxy, token = routed(await route(hub, address, created.instance_id, "echo"))
            return json.loads(await called(proxy, token, "headers"))

    seen = asyncio.run(scenario())

    assert (seen["authorization"], seen["x-cockpit-agent"]) == ("Bearer s3", "kinby")


def test_a_call_larger_than_a_mebibyte_reaches_the_server(tmp_path, echo_port: int):
    text = "x" * (2 * 1024 * 1024)

    async def scenario() -> str:
        hub, port = proxying_hub(tmp_path)
        client = hub_client(hub)
        created = await _started(client, hub, "alice", ECHO_PORT=str(echo_port), ECHO_TOKEN="s3")
        _echo(hub)
        await _pick(client, created.instance_id, McpServerChoice(name="echo"))
        async with served(hub, port=port) as address:
            proxy, token = routed(await route(hub, address, created.instance_id, "echo"))
            return await called(proxy, token, "look", text=text)

    assert asyncio.run(scenario()) == f"looked: {text}"


def test_the_route_to_a_server_whose_variable_the_hub_lacks_names_it(tmp_path):
    async def scenario() -> dict[str, object]:
        hub, port = proxying_hub(tmp_path)
        client = hub_client(hub)
        created = await _started(client, hub, "alice", ECHO_PORT="1")
        _echo(hub)
        await _pick(client, created.instance_id, McpServerChoice(name="echo"))
        async with served(hub, port=port) as address:
            return await route(hub, address, created.instance_id, "echo")

    answer = asyncio.run(scenario())

    assert error_code(answer) == ErrorCode.INVALID_SETUP
    error = answer["error"]
    assert isinstance(error, dict)
    assert list(error["fields"]) == ["ECHO_TOKEN"]


def test_a_secret_only_remote_servers_name_stays_out_of_the_instances_container(tmp_path):
    async def scenario() -> dict[str, str]:
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime, control=FakeControl())
        client = hub_client(hub)
        created = await _started(
            client,
            hub,
            "alice",
            ECHO_PORT="1",
            ECHO_TOKEN="remote",
            LOCAL_KEY="local",
            COCKPIT_SECRET="client",
            ANTHROPIC_API_KEY="recap",
        )
        manifest = hub.instances_directory / str(created.instance_id) / MANIFEST_NAME
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                "[models]\n", '[models]\nrecap = "anthropic:claude-haiku-4-5"\n'
            ),
            encoding="utf-8",
        )
        _echo(hub)
        _library_server(
            hub,
            "cockpit",
            {
                "url": "http://127.0.0.1:1/mcp",
                "headers": {"X-Recap-Key": "${ANTHROPIC_API_KEY}"},
                "oauth": {"clientId": "kinby", "clientSecret": "${COCKPIT_SECRET}"},
            },
        )
        _library_server(
            hub,
            "local",
            {
                "command": "uvx",
                "args": ["echo-server", "${ECHO_PORT}"],
                "env": {"KEY": "${LOCAL_KEY}"},
            },
        )
        await _pick(
            client,
            created.instance_id,
            McpServerChoice(name="echo"),
            McpServerChoice(name="local"),
            McpServerChoice(name="cockpit"),
        )
        accepted = await client.call(
            INSTANCE_RECREATE, InstanceRecreateCommand(instance_id=created.instance_id)
        )
        assert isinstance(accepted, LifecycleOperationResult)
        assert (await finished_operation(client, accepted)).state is OperationState.SUCCEEDED
        return dict(runtime.created[-1].env)

    environment = asyncio.run(scenario())

    assert "ECHO_TOKEN" not in environment
    assert "COCKPIT_SECRET" not in environment
    assert (environment["ECHO_PORT"], environment["LOCAL_KEY"]) == ("1", "local")
    assert environment["ANTHROPIC_API_KEY"] == "recap"


def test_a_renewal_that_cannot_reach_the_server_answers_502_and_tells_the_instance_no_secret(
    tmp_path, oauth_server: OAuthMcpServer, monkeypatch
):
    leaked = "hub-secret-value-1637"

    async def unreachable(*args: object) -> None:
        raise McpSignInUnreachable(f"could not reach https://auth.example/{leaked}")

    async def scenario() -> tuple[int, str]:
        clock = _Clock()
        hub, port = proxying_hub(tmp_path, clock=clock)
        hub.secrets.save("shared", leaked)
        instance_id = await _picked(hub, {"url": oauth_server.url})
        async with served(hub, port=port) as address:
            await _signed_in(hub, instance_id, address)
            clock.now += timedelta(minutes=58)
            proxy, token = routed(await route(hub, address, instance_id))
            monkeypatch.setattr(mcp_sign_in_flow, "renewed", unreachable)
            async with (
                aiohttp.ClientSession() as session,
                session.post(
                    proxy,
                    json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    headers={"Authorization": f"Bearer {token}"},
                ) as answer,
            ):
                return answer.status, f"{answer.reason} {await answer.text()}"

    status, told = asyncio.run(scenario())

    assert status == 502
    assert leaked not in told
