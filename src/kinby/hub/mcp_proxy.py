"""Carry an instance's calls to its remote MCP servers, under a route token the hub signed, with
the server's credentials only the hub holds. The bytes pass as they are: the instance's gate
decides what a call may do (ADR 0139)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID

import aiohttp
from aiohttp import web
from multidict import CIMultiDict

from kinby.contracts import McpServerName
from kinby.core.errors import McpSignInPending, McpSignInUnreachable
from kinby.hub.relay import forwarded_headers

#: How long a route token lets an instance call its server. A turn that outlives it asks again.
ROUTE_TOKEN_TIME = timedelta(minutes=15)
#: The largest request the hub carries. A tool call may hold a whole document or file, well over
#: the hub's own request limit, and the hub keeps the body to send it again after a renewal.
BODY_BYTES = 64 * 1024 * 1024
#: How long the hub waits to reach a server. A stream it opened may then run for as long.
CONNECT_SECONDS = 30


class RouteRefused(StrEnum):
    """Why the hub carries no call on a route, by the status it answers."""

    #: No route token, or one the hub did not sign or that expired.
    UNAUTHENTICATED = "unauthenticated"
    #: A route token for another instance or server.
    FORBIDDEN = "forbidden"


class McpRouteTokens:
    """The route tokens the hub signs, each binding one instance and one of its servers until it
    expires. The key lives as long as the hub's process, so a restart refuses every token and
    each instance asks for a new one."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._key = secrets.token_bytes(32)
        self._clock = clock

    def issue(self, instance_id: UUID, server: McpServerName) -> str:
        expiry = int((self._clock() + ROUTE_TOKEN_TIME).timestamp())
        bound = f"{instance_id}.{server}.{expiry}"
        return f"{bound}.{self._signature(bound)}"

    def refused(
        self, token: str | None, instance_id: UUID, server: McpServerName
    ) -> RouteRefused | None:
        """Why *token* opens no route to the instance's *server*, or None when it does."""
        bound, _, signature = (token or "").rpartition(".")
        if not hmac.compare_digest(signature.encode(), self._signature(bound).encode()):
            return RouteRefused.UNAUTHENTICATED
        issued_to, issued_for, expiry = bound.split(".")
        if int(expiry) <= self._clock().timestamp():
            return RouteRefused.UNAUTHENTICATED
        if (issued_to, issued_for) != (str(instance_id), server):
            return RouteRefused.FORBIDDEN
        return None

    def _signature(self, bound: str) -> str:
        return hmac.new(self._key, bound.encode(), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class McpUpstream:
    """Where the hub carries a route's calls, and the credentials it adds to each."""

    url: str
    headers: Mapping[str, str]
    #: A current access token of the instance's sign-in to the server, renewed when the server
    #: refused the one passed. None for a server with no sign-in.
    access_token: Callable[[str | None], Awaitable[str]] | None


async def proxied(request: web.Request, upstream: McpUpstream) -> web.StreamResponse:
    """Carry *request* to *upstream* and stream its answer back. A server that refuses the
    sign-in's access token is asked once more with the one the hub renews; one whose sign-in
    turned pending answers 401."""
    body = await _body(request)
    headers = forwarded_headers(request.headers)
    headers.popall("Authorization", None)
    headers.update(upstream.headers)
    async with aiohttp.ClientSession(
        auto_decompress=False,
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=CONNECT_SECONDS),
    ) as session:
        try:
            answer = await _sent(session, request.method, upstream, headers, body)
        except McpSignInPending as exc:
            raise web.HTTPUnauthorized(reason="MCP sign-in pending") from exc
        except (aiohttp.ClientError, McpSignInUnreachable) as exc:
            raise web.HTTPBadGateway(reason="MCP server unreachable") from exc
        async with answer:
            response = web.StreamResponse(
                status=answer.status,
                reason=answer.reason,
                headers=forwarded_headers(answer.headers),
            )
            await response.prepare(request)
            async for chunk in answer.content.iter_any():
                await response.write(chunk)
            await response.write_eof()
            return response


async def _body(request: web.Request) -> bytes:
    body = bytearray()
    async for chunk in request.content.iter_any():
        body += chunk
        if len(body) > BODY_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=BODY_BYTES, actual_size=len(body))
    return bytes(body)


async def _sent(
    session: aiohttp.ClientSession,
    method: str,
    upstream: McpUpstream,
    headers: CIMultiDict[str],
    body: bytes,
) -> aiohttp.ClientResponse:
    sent = None
    if upstream.access_token is not None:
        sent = await upstream.access_token(None)
        headers["Authorization"] = f"Bearer {sent}"
    answer = await _request(session, method, upstream.url, headers, body)
    if answer.status != web.HTTPUnauthorized.status_code or upstream.access_token is None:
        return answer
    try:
        renewed = await upstream.access_token(sent)
    except McpSignInPending:
        return answer
    answer.release()
    headers["Authorization"] = f"Bearer {renewed}"
    return await _request(session, method, upstream.url, headers, body)


async def _request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    headers: CIMultiDict[str],
    body: bytes,
) -> aiohttp.ClientResponse:
    # An empty body sent as bytes would add Content-Type and Content-Length to a GET or DELETE.
    return await session.request(
        method, url, headers=headers, data=body or None, allow_redirects=False
    )
