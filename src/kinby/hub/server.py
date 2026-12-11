"""Carry the hub's contract to the browser and to network clients."""

from __future__ import annotations

import hmac
import json
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from aiohttp import web
from multidict import CIMultiDict

from kinby.contracts import (
    CONTRACT_VERSION,
    HUB_ROUTE_FRAME_BYTES,
    HUB_SCOPES,
    AccessToken,
    RoutineName,
    Scope,
)
from kinby.core.contract_server import serve_contract
from kinby.core.routing import Dispatcher
from kinby.hub.access import SESSION_COOKIE, HubAccess, SessionId
from kinby.hub.mcp_proxy import RouteRefused, proxied
from kinby.hub.mcp_sign_ins import CALLBACK_PATH, McpSignIns
from kinby.hub.models import InstanceEndpoint, InstanceRouting, InstanceUnreachable, Signal
from kinby.hub.relay import (
    forward_signal,
    forwarded_headers,
    relay_socket,
    unreachable,
)
from kinby.hub.replies import Replies
from kinby.instance import Serve
from kinby.plugins.routines import signed, strip_signal_credentials

_UNAUTHORIZED = "authentication failed"

WEB_APP = Path("/usr/local/share/kinby/web")
"""Where the hub image carries the built web app."""
SANDBOX = Path(__file__).parent / "sandbox"
"""What a view's page may load: its base stylesheet and Chart.js (ADR 0131)."""


class HubContractServer:
    """Serve the hub's contract at ``/ws``, the browser session's routes, the channels' public
    routes, the route an MCP sign-in comes back to, the instances' routes to their remote MCP
    servers, what a view's page may load, and the web app."""

    def __init__(
        self,
        dispatcher: Dispatcher,
        access: HubAccess,
        routing: InstanceRouting,
        replies: Replies,
        mcp_sign_ins: McpSignIns,
        web_app: Path | None = None,
    ) -> None:
        """Serve ``web_app``, or else the app the hub image carries, when that directory exists."""
        self._dispatcher = dispatcher
        self._access = access
        self._routing = routing
        self._replies = replies
        self._mcp_sign_ins = mcp_sign_ins
        self._web_app = web_app or WEB_APP
        self._runner: web.AppRunner | None = None

    async def start(self, listen: Serve) -> Serve:
        application = web.Application()
        self.add_routes(application)
        runner = web.AppRunner(application)
        await runner.setup()
        site = web.TCPSite(runner, listen.host, listen.port)
        await site.start()
        self._runner = runner
        return Serve(listen.host, site.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def add_routes(self, application: web.Application) -> None:
        """Register the contract first: aiohttp resolves routes in order, and the app is last."""
        application.router.add_post("/auth/login", self._login)
        application.router.add_get("/auth/session", self._session, allow_head=False)
        application.router.add_post("/auth/logout", self._logout)
        application.router.add_get("/ws", self._socket, allow_head=False)
        application.router.add_get(
            "/instances/{instance_id}/ws",
            self._instance_socket,
            allow_head=False,
        )
        application.router.add_post(
            "/instances/{instance_id}/signals/{routine}",
            self._instance_signal,
        )
        application.router.add_get(
            "/instances/{instance_id}/hub",
            self._hub_socket,
            allow_head=False,
        )
        # A container created before the hub route still holds the intake route's address.
        application.router.add_get(
            "/instances/{instance_id}/intake",
            self._hub_socket,
            allow_head=False,
        )
        application.router.add_route("*", "/instances/{instance_id}/mcp/{server}", self._mcp_proxy)
        application.router.add_post("/signals/{routine}", self._aliased_signal)
        application.router.add_post("/lines/{line_id}/signals", self._line_signal)
        application.router.add_post("/channels/{channel_id}/{kind}", self._channel)
        application.router.add_get(CALLBACK_PATH, self._mcp_sign_in, allow_head=False)
        application.router.add_static("/sandbox", SANDBOX)
        if self._web_app.is_dir():
            _add_web_app(application, self._web_app)

    async def _login(self, request: web.Request) -> web.Response:
        session = self._access.login(await _submitted_token(request))
        if session is None:
            raise web.HTTPUnauthorized(reason=_UNAUTHORIZED)
        response = web.json_response({"contract_version": CONTRACT_VERSION})
        response.set_cookie(
            SESSION_COOKIE,
            session,
            httponly=True,
            secure=_cookie_secure(request),
            samesite="Strict",
            path="/",
        )
        return response

    async def _session(self, request: web.Request) -> web.Response:
        """A browser cannot read why an upgrade failed, so it asks whether its session is open."""
        session = request.cookies.get(SESSION_COOKIE)
        if session is None or not self._access.session_open(SessionId(session)):
            raise web.HTTPUnauthorized(reason=_UNAUTHORIZED)
        return web.Response(status=204)

    async def _logout(self, request: web.Request) -> web.Response:
        session = request.cookies.get(SESSION_COOKIE)
        if session is not None:
            self._access.logout(SessionId(session))
        response = web.Response(status=204)
        response.del_cookie(SESSION_COOKIE, path="/")
        return response

    async def _socket(self, request: web.Request) -> web.WebSocketResponse:
        scopes = self._scopes(request)
        if scopes is None:
            raise web.HTTPUnauthorized(reason=_UNAUTHORIZED)
        return await serve_contract(request, self._dispatcher, scopes)

    async def _instance_socket(self, request: web.Request) -> web.WebSocketResponse:
        """Relay to the instance's own ``/ws``, which grants no lifecycle authority."""
        if self._scopes(request) != HUB_SCOPES:
            raise web.HTTPUnauthorized(reason=_UNAUTHORIZED)
        endpoint = await self._reach(request)
        return await relay_socket(
            request, endpoint, self._routing.relayed_approvals(endpoint.instance_id)
        )

    async def _instance_signal(self, request: web.Request) -> web.Response:
        """Webhooks carry their own signature, so the hub authenticates none of them."""
        return await self._routed_signal(request, _instance_id(request))

    async def _hub_socket(self, request: web.Request) -> web.WebSocketResponse:
        """An instance calls the hub with the control token the hub gave it, and nothing else."""
        try:
            instance_id = UUID(request.match_info["instance_id"])
        except ValueError as exc:
            raise web.HTTPUnauthorized(reason=_UNAUTHORIZED) from exc
        endpoint = await self._routing.endpoint(instance_id)
        if isinstance(endpoint, InstanceUnreachable) or not hmac.compare_digest(
            request.headers.get("Authorization", ""), f"Bearer {endpoint.control_token}"
        ):
            raise web.HTTPUnauthorized(reason=_UNAUTHORIZED)
        scopes, dispatcher = self._routing.hub_route(instance_id)
        return await serve_contract(
            request, dispatcher, scopes, max_frame_bytes=HUB_ROUTE_FRAME_BYTES
        )

    async def _mcp_proxy(self, request: web.Request) -> web.StreamResponse:
        """An instance calls a remote MCP server with the route token the hub gave it for that
        server, and the hub adds the server's credentials."""
        try:
            instance_id = UUID(request.match_info["instance_id"])
        except ValueError as exc:
            raise web.HTTPUnauthorized(reason=_UNAUTHORIZED) from exc
        bearer = request.headers.get("Authorization", "")
        upstream = self._routing.mcp_upstream(
            instance_id,
            request.match_info["server"],
            bearer.removeprefix("Bearer ") if bearer.startswith("Bearer ") else None,
        )
        match upstream:
            case RouteRefused.UNAUTHENTICATED:
                raise web.HTTPUnauthorized(reason=_UNAUTHORIZED)
            case RouteRefused.FORBIDDEN:
                raise web.HTTPForbidden(reason="the route token opens another route")
            case _:
                return await proxied(request, upstream)

    async def _channel(self, request: web.Request) -> web.Response:
        """A channel's service calls with what the user sent. Its kind authenticates the call."""
        return await self._replies.receive(
            request.match_info["channel_id"], request.match_info["kind"], request
        )

    async def _mcp_sign_in(self, request: web.Request) -> web.Response:
        """An MCP server's page sends the browser back here. The state the hub issued
        authenticates it, since the session cookie stays behind on a cross-site redirect."""
        page = await self._mcp_sign_ins.finish(request.query)
        if page is None:
            raise web.HTTPBadRequest(
                text="This sign-in link is not one kinby is waiting for, or it expired. "
                "Start the sign-in again from kinby."
            )
        raise web.HTTPSeeOther(page)

    async def _aliased_signal(self, request: web.Request) -> web.Response:
        """The path a webhook was registered with before the hub existed."""
        return await self._routed_signal(request, None)

    async def _routed_signal(self, request: web.Request, instance_id: UUID | None) -> web.Response:
        routine = RoutineName(request.match_info["routine"])
        reached = await self._routing.signal_endpoint(routine, instance_id)
        if isinstance(reached, InstanceUnreachable):
            raise unreachable(reached)
        return await self._signal(request, *reached)

    async def _line_signal(self, request: web.Request) -> web.Response:
        """A line's deliveries keep one address, whichever instance owns the line."""
        try:
            line_id = UUID(request.match_info["line_id"])
        except ValueError as exc:
            raise unreachable(InstanceUnreachable.MISSING) from exc
        reached = await self._routing.intake_endpoint(line_id)
        if isinstance(reached, InstanceUnreachable):
            raise unreachable(reached)
        return await self._signal(request, *reached)

    async def _signal(
        self, request: web.Request, endpoint: InstanceEndpoint, routine: RoutineName
    ) -> web.Response:
        """Forward the signal, then hand it on when the instance accepted it as a new delivery.

        The instance authenticates the signal, so one it rejects or has seen moves no run. A wait
        matches only the headers the instance received. A delivery to a line's intake the hub
        authenticates first, with the secret of the line's workbench, and hands on with the
        owner's control token in place of the signature: the owner holds none of the line's
        secrets.
        """
        headers = forwarded_headers(request.headers)
        line = self._routing.line_delivery(endpoint.instance_id, routine)
        if line is not None:
            if not signed(line.signal, line.secret, headers, await request.read()):
                raise web.HTTPUnauthorized(reason=_UNAUTHORIZED)
            headers = CIMultiDict(strip_signal_credentials(line.signal, headers))
            headers["Authorization"] = f"Bearer {endpoint.control_token}"
        answer = await forward_signal(request, endpoint, routine, headers)
        if answer.status == web.HTTPAccepted.status_code:
            self._routing.signal_accepted(
                endpoint.instance_id,
                Signal(routine, forwarded_headers(request.headers), await request.read()),
            )
        return answer

    async def _reach(self, request: web.Request) -> InstanceEndpoint:
        return _reached(await self._routing.endpoint(_instance_id(request)))

    def _scopes(self, request: web.Request) -> frozenset[Scope] | None:
        """A bearer token authenticates any client; a cookie only from the hub's own page."""
        header = request.headers.get("Authorization")
        if header is not None:
            if not header.startswith("Bearer "):
                return None
            return self._access.bearer_scopes(header.removeprefix("Bearer "))
        session = request.cookies.get(SESSION_COOKIE)
        if session is None or not _same_origin(request):
            return None
        return HUB_SCOPES if self._access.session_open(SessionId(session)) else None


def _instance_id(request: web.Request) -> UUID:
    try:
        return UUID(request.match_info["instance_id"])
    except ValueError as exc:
        raise unreachable(InstanceUnreachable.MISSING) from exc


def _reached(endpoint: InstanceEndpoint | InstanceUnreachable) -> InstanceEndpoint:
    if isinstance(endpoint, InstanceUnreachable):
        raise unreachable(endpoint)
    return endpoint


def _add_web_app(application: web.Application, web_app: Path) -> None:
    """Serve the built app: assets by name, every other path the app's own index."""

    async def page(request: web.Request) -> web.FileResponse:
        index = web_app / "index.html"
        if not index.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(index, headers={"Cache-Control": "no-cache"})

    assets = web_app / "assets"
    if assets.is_dir():
        application.router.add_static("/assets", assets)
    application.router.add_get("/{tail:.*}", page)


async def _submitted_token(request: web.Request) -> AccessToken:
    """Read the one field the login body carries, and nothing else from it."""
    try:
        body = await request.json()
    except json.JSONDecodeError as exc:
        raise web.HTTPBadRequest(reason="the login body is not JSON") from exc
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str):
        raise web.HTTPBadRequest(reason="the login body carries no token")
    return AccessToken(token)


def _same_origin(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    host = request.headers.get("Host")
    return origin is not None and host is not None and urlsplit(origin).netloc == host


def _cookie_secure(request: web.Request) -> bool:
    """Mark Secure on HTTPS, including a request Caddy forwarded as https."""
    if request.secure:
        return True
    forwarded = request.headers.get("X-Forwarded-Proto", "")
    return forwarded.split(",", 1)[0].strip().lower() == "https"
