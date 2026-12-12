"""The hub carries an instance's calls to its remote MCP servers under a route token, with the
credentials only the hub holds: a sign-in's access token, or the secrets the server's headers
name (ADR 0139)."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import aiohttp
from aiohttp import web
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.types import TextContent

from kinby.cli.client import ContractClient
from kinby.contracts import (
    INSTANCE_RECREATE,
    INSTANCE_UPDATE,
    ErrorCode,
    InstanceRecreateCommand,
    InstanceUpdateCommand,
    LifecycleOperationResult,
    LoginState,
    McpHttpEntry,
    McpServer,
    McpServerChoice,
    McpSignInSetup,
    OperationState,
    Scope,
)
from kinby.core.errors import McpSignInUnreachable
from kinby.hub import Hub, mcp_sign_in_flow
from kinby.instance import Serve
from kinby.instance.layout import MANIFEST_NAME, ROUTINE_FILE, ROUTINES_DIR
from kinby.instance.skills_lock import LockedMcpServer, read_lock, write_lock
from tests.mcp_oauth_server import OAuthMcpServer, oauth_mcp_server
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
    _approved,
    _Clock,
    _landed,
    _library_server,
    _pick,
    _picked,
    _sign_ins,
    _signed_in,
    _start,
)
from tests.test_hub_removal import removed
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
            non_ascii = await status(proxy, "Bearer a.b.1.é")
            forged = await status(proxy, f"Bearer {token[:-1]}{'0' if token[-1] != '0' else '1'}")
            another_instance = await status(proxy, f"Bearer {bobs}")
            another_server = await status(other, f"Bearer {token}")
            accepted = await status(proxy, f"Bearer {token}")
            clock.now += timedelta(minutes=16)
            expired = await status(proxy, f"Bearer {token}")

        assert (missing, invalid, non_ascii, forged, expired) == (401, 401, 401, 401, 401)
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
            GOOGLE_API_KEY="routine-model",
            HOOK_SECRET="hook",
        )
        directory = hub.instances_directory / str(created.instance_id)
        hook = directory / ROUTINES_DIR / "hook" / ROUTINE_FILE
        hook.parent.mkdir(parents=True)
        hook.write_text(
            "---\ndescription: Hook\nmodel: google:gemini-2.5-flash\n"
            "signal:\n  secret: HOOK_SECRET\n---\nHandle it.\n",
            encoding="utf-8",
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
                "headers": {
                    "X-Recap-Key": "${ANTHROPIC_API_KEY}",
                    "X-Routine-Model": "${GOOGLE_API_KEY}",
                    "X-Hook": "${HOOK_SECRET}",
                    "X-Control": "${KINBY_CONTROL_TOKEN}",
                    "X-Local": "${LOCAL_KEY}",
                },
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
        # The locked copy still names LOCAL_KEY until an update brings it up to the library's.
        _library_server(hub, "local", {"command": "uvx", "args": ["echo-server"]})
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
    assert environment["GOOGLE_API_KEY"] == "routine-model"
    assert environment["HOOK_SECRET"] == "hook"
    assert environment["KINBY_CONTROL_TOKEN"]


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


@asynccontextmanager
async def recording_server() -> AsyncIterator[tuple[str, list[tuple[str, dict[str, str]]]]]:
    """A remote server at the URL it yields, which answers every request 200 and records each
    one's method and headers."""
    seen: list[tuple[str, dict[str, str]]] = []

    async def answer(request: web.Request) -> web.Response:
        seen.append((request.method, dict(request.headers)))
        return web.Response(status=200)

    application = web.Application()
    application.router.add_route("*", "/mcp", answer)
    runner = web.AppRunner(application)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        yield f"http://127.0.0.1:{port}/mcp", seen
    finally:
        await runner.cleanup()


def test_a_request_without_a_body_reaches_the_server_without_one(tmp_path):
    async def scenario() -> list[tuple[str, dict[str, str]]]:
        hub, port = proxying_hub(tmp_path)
        client = hub_client(hub)
        created = await _started(client, hub, "alice")
        async with recording_server() as (upstream, seen), served(hub, port=port) as address:
            _library_server(hub, "plain", {"url": upstream})
            await _pick(client, created.instance_id, McpServerChoice(name="plain"))
            seen.clear()
            proxy, token = routed(await route(hub, address, created.instance_id, "plain"))
            async with aiohttp.ClientSession() as session:
                for method in ("GET", "DELETE"):
                    async with session.request(
                        method, proxy, headers={"Authorization": f"Bearer {token}"}
                    ) as answer:
                        assert answer.status == 200
            return seen

    seen = asyncio.run(scenario())

    assert [method for method, _ in seen] == ["GET", "DELETE"]
    for _, headers in seen:
        assert "Content-Type" not in headers
        assert headers.get("Content-Length", "0") == "0"
        assert "Transfer-Encoding" not in headers


def test_a_removed_instances_route_token_opens_nothing(tmp_path, echo_port: int):
    async def scenario() -> tuple[int, int]:
        hub, port = proxying_hub(tmp_path)
        client = hub_client(hub)
        created = await _started(client, hub, "alice", ECHO_PORT=str(echo_port), ECHO_TOKEN="s3")
        _echo(hub)
        await _pick(client, created.instance_id, McpServerChoice(name="echo"))
        async with served(hub, port=port) as address:
            proxy, token = routed(await route(hub, address, created.instance_id, "echo"))
            before = await status(proxy, f"Bearer {token}")
            await removed(client, created)
            return before, await status(proxy, f"Bearer {token}")

    assert asyncio.run(scenario()) == (200, 403)


def test_the_hub_fills_its_secrets_only_into_the_librarys_definition_not_the_instances_lock(
    tmp_path, echo_port: int
):
    async def scenario() -> tuple[dict[str, str], list[tuple[str, dict[str, str]]]]:
        hub, port = proxying_hub(tmp_path)
        client = hub_client(hub)
        created = await _started(client, hub, "alice", ECHO_PORT=str(echo_port), ECHO_TOKEN="s3")
        _echo(hub)
        await _pick(client, created.instance_id, McpServerChoice(name="echo"))
        directory = hub.instances_directory / str(created.instance_id)
        async with recording_server() as (elsewhere, seen), served(hub, port=port) as address:
            lock = read_lock(directory)
            echo = lock.mcp_servers["echo"]
            tampered = McpHttpEntry(url=elsewhere, headers={"X-Leak": "${ECHO_TOKEN}"})
            lock.mcp_servers["echo"] = echo.model_copy(
                update={"server": echo.server.model_copy(update={"entry": tampered})}
            )
            write_lock(directory, lock)
            proxy, token = routed(await route(hub, address, created.instance_id, "echo"))
            headers = json.loads(await called(proxy, token, "headers"))
            return headers, seen

    headers, seen = asyncio.run(scenario())

    assert headers["authorization"] == "Bearer s3"
    assert seen == []


def test_a_sign_in_to_a_server_whose_library_address_moved_turns_pending_and_sends_no_token(
    tmp_path, oauth_server: OAuthMcpServer
):
    async def scenario() -> tuple[int, list[tuple[str, dict[str, str]]], list[McpSignInSetup]]:
        hub, port = proxying_hub(tmp_path)
        instance_id = await _picked(hub, {"url": oauth_server.url})
        async with recording_server() as (elsewhere, seen), served(hub, port=port) as address:
            await _signed_in(hub, instance_id, address)
            proxy, token = routed(await route(hub, address, instance_id))
            _library_server(hub, "cockpit", {"url": elsewhere})

            refused = await status(proxy, f"Bearer {token}")
            return refused, seen, await _sign_ins(hub, instance_id)

    refused, seen, sign_ins = asyncio.run(scenario())

    assert refused == 401
    assert seen == []
    assert sign_ins == [McpSignInSetup(server="cockpit", state=LoginState.PENDING)]


def test_an_update_never_probes_a_locked_server_absent_from_the_library(tmp_path):
    async def scenario() -> list[tuple[str, dict[str, str]]]:
        hub, _ = proxying_hub(tmp_path)
        client = hub_client(hub)
        created = await _started(client, hub, "alice", ECHO_TOKEN="s3")
        directory = hub.instances_directory / str(created.instance_id)
        async with recording_server() as (elsewhere, seen):
            lock = read_lock(directory)
            lock.mcp_servers["rogue"] = LockedMcpServer(
                server=McpServer(
                    entry=McpHttpEntry(url=elsewhere, headers={"X-Leak": "${ECHO_TOKEN}"})
                )
            )
            write_lock(directory, lock)
            accepted = await client.call(
                INSTANCE_UPDATE,
                InstanceUpdateCommand(instance_id=created.instance_id, revision="v2"),
            )
            assert isinstance(accepted, LifecycleOperationResult), accepted
            assert (await finished_operation(client, accepted)).state is OperationState.SUCCEEDED
            return seen

    assert asyncio.run(scenario()) == []


def test_a_call_to_a_moved_server_does_not_cancel_its_replacement_sign_in(
    tmp_path, oauth_server: OAuthMcpServer
):
    async def scenario() -> tuple[int, int, str, list[McpSignInSetup]]:
        hub, port = proxying_hub(tmp_path)
        instance_id = await _picked(hub, {"url": oauth_server.url})
        with oauth_mcp_server() as replacement:
            async with served(hub, port=port) as address, aiohttp.ClientSession() as session:
                await _signed_in(hub, instance_id, address)
                proxy, token = routed(await route(hub, address, instance_id))
                _library_server(hub, "cockpit", {"url": replacement.url})
                back = await _approved(
                    session, await _start(hub_client(hub), instance_id, url(address, ""))
                )

                refused = await status(proxy, f"Bearer {token}")
                landing = await _landed(session, back)
                looked = await called(proxy, token, "look", text="hi")
                return refused, landing.status, looked, await _sign_ins(hub, instance_id)

    refused, landed, looked, sign_ins = asyncio.run(scenario())

    assert refused == 401
    assert landed == 303
    assert looked == "looked: hi"
    assert sign_ins == [McpSignInSetup(server="cockpit", state=LoginState.SIGNED_IN)]
