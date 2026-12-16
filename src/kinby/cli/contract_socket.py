"""Drive a contract server over one WebSocket that reconnects under the client."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import AsyncGenerator, AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from http import HTTPStatus
from ipaddress import ip_address
from itertools import count
from urllib.parse import urlparse
from uuid import UUID

import aiohttp

from kinby.cli.client import ContractClient
from kinby.contracts import (
    INSTANCE_SCOPES,
    RESULT_MODELS,
    UPDATE_MODELS,
    AccessToken,
    CallFrame,
    CancelFrame,
    ClientFrame,
    ContractModel,
    ControlToken,
    EndFrame,
    ErrorCode,
    ErrorEnvelope,
    ErrorFrame,
    FrameId,
    ItemFrame,
    ResultFrame,
    Scope,
    Stream,
    StreamUpdate,
    SubscribedFrame,
    SubscribeFrame,
    UpdateToken,
    parse_server_frame,
)

TOKEN_VARIABLE = "KINBY_TOKEN"
_SECURE_SCHEMES = frozenset({"https", "wss"})
_PLAIN_SCHEMES = frozenset({"http", "ws"})
_LOOPBACK_NAMES = frozenset({"localhost", "localhost."})
#: Full-jitter backoff between reconnects, in seconds.
FIRST_BACKOFF = 0.5
LAST_BACKOFF = 30.0
#: The item field carrying a subscription's position, and the command field that resumes from it.
_SEQUENCE = "sequence"
_AFTER_SEQUENCE = "after_sequence"

_logger = logging.getLogger(__name__)

CONNECTION_LOST = ErrorEnvelope(
    code=ErrorCode.CONNECTION_LOST,
    message="The connection dropped before the call returned. Read the events to see its outcome.",
    retryable=False,
)
AUTHENTICATION_FAILED = ErrorEnvelope(
    code=ErrorCode.PERMISSION_DENIED,
    message="The contract server rejected the token.",
    retryable=False,
)
UNANSWERED = ErrorEnvelope(
    code=ErrorCode.CONNECTION_LOST,
    message="The contract server did not answer before the client gave up waiting.",
    retryable=False,
)
UNANSWERED_CALL = ErrorEnvelope(
    code=ErrorCode.CONNECTION_LOST,
    message="The call went out and the contract server did not answer before the client gave up "
    "waiting. The call may have run all the same.",
    retryable=False,
)
UNREADABLE = ErrorEnvelope(
    code=ErrorCode.INTERNAL,
    message="The contract server answered with something this client could not read.",
    retryable=False,
)


class InsecureContractUrl(ValueError):
    """The URL would send the control token in the clear to a remote host."""


@dataclass(frozen=True)
class _Call:
    """One unary call in flight: the model its result arrives as, and who waits for it."""

    result: type[ContractModel]
    answer: asyncio.Future[ContractModel]


@dataclass
class _Subscription:
    """One open subscription: what it asked for, and how far its items have come."""

    id: FrameId
    method: str
    params: Mapping[str, object]
    item: type[ContractModel]
    opened: asyncio.Future[int | ErrorEnvelope]
    items: asyncio.Queue[ContractModel | None]
    last_sequence: int = 0
    update: type[ContractModel] | None = None
    #: How much of each draft it has handed on, by message id.
    drafted: dict[UUID, int] = field(default_factory=dict)
    #: Where each draft goes on from since the last resubscribe, whose first update for it carries
    #: the whole draft again (ADR 0141).
    resumed_at: dict[UUID, int] = field(default_factory=dict)

    def frame(self) -> SubscribeFrame:
        """Ask from the last sequence seen, so asking again neither repeats nor skips an item."""
        params = (
            {**self.params, _AFTER_SEQUENCE: self.last_sequence}
            if self.last_sequence
            else self.params
        )
        return SubscribeFrame.model_validate(
            {"id": self.id, "method": self.method, "params": params}
        )

    def subscribed(self) -> None:
        self.resumed_at = dict(self.drafted)

    def receive(self, payload: Mapping[str, object]) -> None:
        if self.update is not None and _SEQUENCE not in payload:
            update = _validated(self.update, payload)
            if isinstance(update, StreamUpdate):
                update = self._unseen(update)
            if update is not None:
                self.items.put_nowait(update)
            return
        sequence = payload.get(_SEQUENCE)
        if isinstance(sequence, int):
            self.last_sequence = sequence
        self.items.put_nowait(_validated(self.item, payload))

    def _unseen(self, update: StreamUpdate) -> StreamUpdate | None:
        text = update.text[self.resumed_at.pop(update.message_id, 0) :]
        if not text:
            return None
        self.drafted[update.message_id] = self.drafted.get(update.message_id, 0) + len(text)
        return StreamUpdate(message_id=update.message_id, text=text)

    def fail(self, error: ErrorEnvelope) -> bool:
        """Answer a subscription that never opened; once open, an error is one more item."""
        if self.opened.done():
            self.items.put_nowait(error)
            return False
        self.opened.set_result(error)
        return True

    def close(self) -> None:
        self.items.put_nowait(None)


class ContractSocket:
    """The two callables of a contract client, answered over a socket that comes and goes."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        answer_within: float | None = None,
    ) -> None:
        self._session = session
        self._url = url
        self._answer_within = answer_within
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._live = asyncio.Event()
        self._stopped: ErrorEnvelope | None = None
        self._calls: dict[FrameId, _Call] = {}
        self._subscriptions: dict[FrameId, _Subscription] = {}
        self._ids = count(1)

    @asynccontextmanager
    async def connected(self) -> AsyncIterator[None]:
        """Hold the connection open for the body, reconnecting whenever it drops."""
        connecting = asyncio.create_task(self._connect())
        try:
            yield
        finally:
            connecting.cancel()
            with suppress(asyncio.CancelledError):
                await connecting

    async def dispatch(
        self,
        method: str,
        params: Mapping[str, object],
        scopes: Collection[Scope],
    ) -> ContractModel:
        """Scopes ride on the token: the contract server decides what this connection holds."""
        del scopes
        deadline = self._deadline()
        unreachable = await self._unreachable(deadline)
        if unreachable is not None:
            return unreachable
        frame_id = self._next_id()
        answer: asyncio.Future[ContractModel] = asyncio.get_running_loop().create_future()
        self._calls[frame_id] = _Call(RESULT_MODELS[method], answer)
        try:
            sent = await self._send(
                CallFrame.model_validate({"id": frame_id, "method": method, "params": params})
            )
            if not sent:
                return CONNECTION_LOST
            async with asyncio.timeout_at(deadline):
                return await answer
        except TimeoutError:
            return UNANSWERED_CALL
        finally:
            del self._calls[frame_id]

    async def subscribe(
        self,
        method: str,
        params: Mapping[str, object],
        scopes: Collection[Scope],
    ) -> Stream[ContractModel] | ErrorEnvelope:
        del scopes
        unreachable = await self._unreachable(self._deadline())
        if unreachable is not None:
            return unreachable
        frame_id = self._next_id()
        subscription = _Subscription(
            frame_id,
            method,
            params,
            RESULT_MODELS[method],
            asyncio.get_running_loop().create_future(),
            asyncio.Queue(),
            update=UPDATE_MODELS.get(method),
        )
        self._subscriptions[frame_id] = subscription
        await self._send(subscription.frame())
        head_sequence = await subscription.opened
        if isinstance(head_sequence, ErrorEnvelope):
            return head_sequence
        return Stream(head_sequence, self._items(subscription))

    def _deadline(self) -> float | None:
        """The loop time by which a call starting now is answered, or None to wait without end."""
        if self._answer_within is None:
            return None
        return asyncio.get_running_loop().time() + self._answer_within

    async def _unreachable(self, deadline: float | None) -> ErrorEnvelope | None:
        """Wait for a live connection, and say why a call cannot go out without one."""
        try:
            async with asyncio.timeout_at(deadline):
                await self._live.wait()
        except TimeoutError:
            return UNANSWERED
        return self._stopped

    async def _connect(self) -> None:
        """Reconnect with full-jitter backoff until the body is done, or a refusal is final."""
        attempt = 0
        while self._stopped is None:
            try:
                async with self._session.ws_connect(self._url) as socket:
                    attempt = 0
                    await self._opened(socket)
                    async for message in socket:
                        if message.type is aiohttp.WSMsgType.TEXT:
                            self._answer(parse_server_frame(message.data))
            except aiohttp.WSServerHandshakeError as refusal:
                self._stopped = _final_refusal(refusal.status)
                _logger.info("The contract server refused the connection: %s", refusal)
            except (aiohttp.ClientError, OSError) as failure:
                _logger.info("The contract server connection failed: %s", failure)
            self._dropped()
            if self._stopped is None:
                await asyncio.sleep(_backoff(attempt))
                attempt += 1

    async def _opened(self, socket: aiohttp.ClientWebSocketResponse) -> None:
        self._socket = socket
        for subscription in list(self._subscriptions.values()):
            await self._send(subscription.frame())
        self._live.set()

    def _dropped(self) -> None:
        """ADR 0048: a call in flight when the socket drops fails, and is never retried."""
        self._socket = None
        self._live.clear()
        for call in self._calls.values():
            if not call.answer.done():
                call.answer.set_result(self._stopped or CONNECTION_LOST)
        if self._stopped is None:
            return
        for subscription in self._subscriptions.values():
            subscription.fail(self._stopped)
            subscription.close()
        self._subscriptions.clear()
        self._live.set()

    async def _items(self, subscription: _Subscription) -> AsyncGenerator[ContractModel]:
        try:
            while (item := await subscription.items.get()) is not None:
                yield item
        finally:
            await self._cancel(subscription)

    async def _cancel(self, subscription: _Subscription) -> None:
        if self._subscriptions.pop(subscription.id, None) is not None:
            await self._send(CancelFrame(id=subscription.id))

    def _answer(self, frame: ContractModel) -> None:
        match frame:
            case ResultFrame():
                self._resolve(frame.id, frame.result)
            case SubscribedFrame():
                self._open(frame)
            case ItemFrame():
                self._item(frame)
            case EndFrame():
                self._end(frame)
            case ErrorFrame() if frame.id is not None:
                self._error(frame.id, frame.error)
            case ErrorFrame():
                self._fail_pending(frame.error)
            case ErrorEnvelope():
                self._fail_pending(UNREADABLE)

    def _fail_pending(self, error: ErrorEnvelope) -> None:
        """Unblock every waiter that a frame without an id cannot name."""
        for call in self._calls.values():
            if not call.answer.done():
                call.answer.set_result(error)
        for frame_id, subscription in list(self._subscriptions.items()):
            if not subscription.opened.done() and subscription.fail(error):
                del self._subscriptions[frame_id]

    def _resolve(self, frame_id: FrameId, payload: Mapping[str, object]) -> None:
        call = self._calls.get(frame_id)
        if call is not None and not call.answer.done():
            call.answer.set_result(_validated(call.result, payload))

    def _open(self, frame: SubscribedFrame) -> None:
        subscription = self._subscriptions.get(frame.id)
        if subscription is None:
            return
        subscription.subscribed()
        if not subscription.opened.done():
            subscription.opened.set_result(frame.head_sequence)

    def _item(self, frame: ItemFrame) -> None:
        subscription = self._subscriptions.get(frame.id)
        if subscription is not None:
            subscription.receive(frame.item)

    def _end(self, frame: EndFrame) -> None:
        subscription = self._subscriptions.pop(frame.id, None)
        if subscription is not None:
            subscription.close()

    def _error(self, frame_id: FrameId, error: ErrorEnvelope) -> None:
        call = self._calls.get(frame_id)
        if call is not None and not call.answer.done():
            call.answer.set_result(error)
            return
        subscription = self._subscriptions.get(frame_id)
        if subscription is not None and subscription.fail(error):
            del self._subscriptions[frame_id]

    def _next_id(self) -> FrameId:
        return FrameId(str(next(self._ids)))

    async def _send(self, frame: ClientFrame) -> bool:
        socket = self._socket
        if socket is None or socket.closed:
            return False
        try:
            await socket.send_str(frame.model_dump_json())
        except aiohttp.ClientError, ConnectionError:
            return False
        return True


@asynccontextmanager
async def contract_client(
    url: str,
    token: ControlToken | AccessToken | UpdateToken,
    *,
    answer_within: float | None = None,
) -> AsyncIterator[ContractClient]:
    """Open a client on an instance's or a hub's contract server, with a bearer token.

    With ``answer_within`` seconds, a call gives up that long after it started: it answers
    `UNANSWERED` when no connection came up, and `UNANSWERED_CALL` when it went out and no
    reply came back. A subscription waits that long for a connection. Without it, both wait
    for the socket to come back.
    """
    protected = protected_contract_url(url)
    headers = {"Authorization": f"Bearer {token}"}
    async with aiohttp.ClientSession(headers=headers) as session:
        contract = ContractSocket(session, protected, answer_within)
        async with contract.connected():
            yield ContractClient(contract.dispatch, contract.subscribe, INSTANCE_SCOPES)


def protected_contract_url(url: str) -> str:
    """Refuse a URL that would send the control token in the clear off this machine."""
    parsed = urlparse(url)
    scheme = parsed.scheme.casefold()
    if scheme in _SECURE_SCHEMES:
        return url
    host = parsed.hostname
    if scheme in _PLAIN_SCHEMES and host is not None and _loopback(host):
        return url
    target = host or url
    raise InsecureContractUrl(
        f"Refusing to send the control token over plaintext to {target}. "
        "Use https:// or wss://, or a loopback http:// or ws:// address."
    )


def _loopback(host: str) -> bool:
    if host.casefold() in _LOOPBACK_NAMES:
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _final_refusal(status: int) -> ErrorEnvelope | None:
    """The error a refused handshake stops the socket with, or None when a retry may succeed."""
    match status:
        case HTTPStatus.REQUEST_TIMEOUT | HTTPStatus.TOO_MANY_REQUESTS:
            return None
        case _ if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            return None
        case HTTPStatus.UNAUTHORIZED:
            return AUTHENTICATION_FAILED
        case HTTPStatus.FORBIDDEN:
            code = ErrorCode.PERMISSION_DENIED
        case HTTPStatus.NOT_FOUND:
            code = ErrorCode.NOT_FOUND
        case _:
            code = ErrorCode.INVALID_ARGUMENT
    return ErrorEnvelope(
        code=code,
        message=f"The contract server answered HTTP {status} instead of opening a socket. "
        "Check the URL, which must end in /ws.",
        retryable=False,
    )


def _backoff(attempt: int) -> float:
    """Full jitter under a doubling ceiling, so many clients never retry in step."""
    return random.uniform(0, min(LAST_BACKOFF, FIRST_BACKOFF * 2**attempt))


def _validated(model: type[ContractModel], payload: Mapping[str, object]) -> ContractModel:
    try:
        return model.model_validate(payload)
    except ValueError:
        return UNREADABLE
