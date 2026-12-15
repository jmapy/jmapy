# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
JMAP over WebSocket (RFC 8887): requests, and pushes, over one connection.

A server with the WebSocket capability takes API requests over a long-lived
connection, answering each as it is done, in any order; and, if it says it
supportsPush, pushes state changes over it as well, in place of the event source.
While a session runs with enable_ws, its WebSocketConnection keeps a connection
to the server's WebSocket open in the background, connecting again whenever it
drops. Requests go over it while it is open, and over HTTP while it isn't.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urljoin

from aiohttp import ClientError, ClientWebSocketResponse, WSMsgType
from aiohttp.client import DEFAULT_TIMEOUT
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.alias_generators import to_camel

from jmapy.capability.core.models import ProblemDetails
from jmapy.capability.core.push import StateChange
from jmapy.errors import (
    CapabilityNotSupportedError,
    JMAPYConnectionError,
    JMAPYError,
    JMAPYResponseError,
)
from jmapy.models import JMAPResponse

if TYPE_CHECKING:
    from jmapy.session import JMAPSession

_logger = logging.getLogger(__name__)

WEBSOCKET_URN = "urn:ietf:params:jmap:websocket"
SUBPROTOCOL = "jmap"
"""The WebSocket subprotocol a server speaks JMAP in (RFC 8887, section 3)."""

_OBJECT: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])
_BAD_REQUEST = 400

type _Socket = ClientWebSocketResponse[Literal[True]]
type _Answer = JMAPResponse | Exception
type _Outcome = Literal["refused", "reopened", "closed"]


class WebSocketSettings(BaseModel):
    """The server's WebSocket capability (RFC 8887, section 4.1)."""

    url: str
    """Where the WebSocket is: a wss:// URL."""
    supports_push: bool = False
    """Whether the server pushes state changes over the connection, when asked to."""

    model_config = {"alias_generator": to_camel, "frozen": True}  # pyright: ignore[reportUnannotatedClassAttribute]


class WebSocketConnection:
    """
    The session's connection to the server's WebSocket, kept open while it runs.

    Requests go over it while it is open (see request), and pushes too if the
    server supportsPush: the event source stands aside meanwhile, taking over
    whenever the WebSocket can't push, and handing back when it can again. A
    connection that can't be made or that drops is made again after a wait that
    doubles with each failure in a row, as the event source's is
    (push_retry_delay, push_retry_maximum). A server that won't speak JMAP over it
    isn't asked again until its session resource changes.
    """

    heartbeat: float = 30.0
    """
    Seconds between the pings that keep the connection alive. A connection whose
    server doesn't answer one in half that is taken to be dead and made again.
    """

    def __init__(
        self,
        session: "JMAPSession",
        *,
        heard: Callable[[StateChange], Awaitable[None]],
        wanted: Callable[[], set[str]],
        handover: Callable[[], None],
    ) -> None:
        """
        Make the connection of `session`, which start opens.

        Each StateChange the server pushes is given to `heard`, in order. `wanted`
        gives the types to have pushed, or {"*"} for every type. `handover` is
        called when carrying changes, to have the event source stand aside, as the
        WebSocket carries pushes, or take over again.
        """
        self.session: JMAPSession = session
        self._heard: Callable[[StateChange], Awaitable[None]] = heard
        self._wanted: Callable[[], set[str]] = wanted
        self._handover: Callable[[], None] = handover
        self._socket: _Socket | None = None
        self._connected_with: tuple[str | None, WebSocketSettings] | None = None
        """The Accept-Language and the settings that the connection was made with."""
        self._refused: WebSocketSettings | None = None
        """The settings of a server that wouldn't speak JMAP over its WebSocket."""
        self._reopening: bool = False
        self._waiting: dict[str, asyncio.Future[_Answer]] = {}
        """The requests sent and not yet answered, by id."""
        self._sent: int = 0
        self._idle: asyncio.Event = asyncio.Event()
        """Set while no request waits for its answer."""
        self._pushing_on: tuple[_Socket, str] | None = None
        """The connection that pushes, and the URL it was made to."""
        self._enabled_on: _Socket | None = None
        """The connection that the server was last asked to push over."""
        self._carrying: bool = False
        self._push_states: dict[str, str] = {}
        """The last pushState that each WebSocket URL gave."""
        self._push_lock: asyncio.Lock = asyncio.Lock()
        self._changes: asyncio.Queue[StateChange] = asyncio.Queue()
        self._wake: asyncio.Event = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def settings(self) -> WebSocketSettings | None:
        """The server's WebSocket capability; None if it has none that can be read."""
        try:
            return self.session.setting(WEBSOCKET_URN, WebSocketSettings)
        except (CapabilityNotSupportedError, ValidationError):
            return None

    @property
    def connected(self) -> bool:
        """Whether the connection is open: requests go over it while it is."""
        return self._socket is not None

    @property
    def pushing(self) -> bool:
        """Whether the connection is open, and the server pushes over it."""
        return self._pushing_on is not None

    @property
    def carrying(self) -> bool:
        """
        Whether pushes are the WebSocket's to carry, so the event source stands aside.

        It is from when a server that supportsPush is connected to, and from the
        start for one whose session resource says so, until a connection to it
        fails.
        """
        return self._carrying

    def start(self) -> None:
        """Keep a connection open from now on, until stop."""
        self._idle = asyncio.Event()
        self._idle.set()
        self._push_lock = asyncio.Lock()
        self._changes = asyncio.Queue()
        self._wake = asyncio.Event()
        settings = self.settings
        # The event source waits for a connection to fail before it connects.
        self._carrying = settings is not None and settings.supports_push
        self._spawn(self._keep(), "jmapy-websocket")
        self._spawn(self._deliver(), "jmapy-websocket-changes")

    async def stop(self) -> None:
        """Close the connection, failing the requests that wait for an answer."""
        tasks = list(self._tasks)
        for task in tasks:
            _ = task.cancel()
        _ = await asyncio.gather(*tasks, return_exceptions=True)
        self._carrying = False

    def session_changed(self) -> None:
        """
        Follow the session resource's new WebSocket capability.

        A connection made with other settings is made again, once the requests
        sent over it are answered, and a server that refused to speak JMAP is
        asked again.
        """
        if (
            (socket := self._socket) is not None
            and not self._reopening
            and self._connected_with != (self._language, self.settings)
        ):
            self._reopen(socket)
        self._wake.set()

    def listen_for(self) -> bool:
        """
        Have the server push the changes of the types wanted now, if it does.

        Return whether pushes are the WebSocket's to carry: if so, the event
        source has no part in them.
        """
        if (pushing_on := self._pushing_on) is not None:
            self._spawn(self._push(*pushing_on), "jmapy-websocket-push")
        return self._carrying

    async def request(self, body: Mapping[str, object]) -> JMAPResponse | None:
        """
        Send `body`, an API request, over the connection, and return the answer.

        None if there is no connection to send it over or it couldn't be sent: send
        it over HTTP then. JMAPYConnectionError if the connection closes before the
        server answers, as the server may have carried it out or not; and as over
        HTTP, JMAPYRequestError if the server refuses it, and TimeoutError if it
        doesn't answer within the session's total timeout. A server may refuse a
        request without naming it, as Stalwart does one it can't read: that
        request waits out the timeout.
        """
        socket = self._usable()
        if socket is None:
            return None
        self._sent += 1
        request_id = f"r{self._sent}"
        answer: asyncio.Future[_Answer] = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = answer
        self._idle.clear()
        timeout = (self.session.timeout or DEFAULT_TIMEOUT).total
        try:
            try:
                await socket.send_json({"@type": "Request", "id": request_id, **body})
            except (ClientError, ConnectionError):
                return None
            async with asyncio.timeout(timeout):
                answered = await answer
        except TimeoutError as error:
            msg = f"The server didn't answer request {request_id} in {timeout}s"
            raise TimeoutError(msg) from error
        finally:
            _ = self._waiting.pop(request_id, None)
            if not self._waiting:
                self._idle.set()
        if isinstance(answered, Exception):
            raise answered
        return answered

    @property
    def _language(self) -> str | None:
        return self.session.accept_language

    def _usable(self) -> _Socket | None:
        """
        Return the connection to send a request over, if there is one.

        One made with another Accept-Language, which only the handshake sends, or
        other settings, is made again, so the request goes over HTTP.
        """
        socket = self._socket
        if socket is None or self._reopening:
            return None
        if self._connected_with != (self._language, self.settings):
            self._reopen(socket)
            return None
        return socket

    def _reopen(self, socket: _Socket) -> None:
        """Make the connection again, once its requests are answered."""
        self._reopening = True
        self._spawn(self._close_when_idle(socket), "jmapy-websocket-reopen")

    async def _close_when_idle(self, socket: _Socket) -> None:
        _ = await self._idle.wait()
        _ = await socket.close()

    def _spawn(self, work: Coroutine[Any, Any, None], name: str) -> None:
        task = asyncio.create_task(work, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _hand_back(self) -> None:
        """Have the event source carry the pushes, if the WebSocket did."""
        if self._carrying:
            self._carrying = False
            self._handover()

    async def _keep(self) -> None:
        """Keep a connection open, making it again whenever it closes."""
        core = self.session.core
        delay = core.push_retry_delay
        while True:
            self._wake.clear()
            settings = self.settings
            if settings is None or settings == self._refused:
                self._hand_back()
                _ = await self._wake.wait()
                continue
            url = urljoin(self.session.session_url or "", settings.url)
            try:
                outcome = await self._connect(url, settings)
            # A JMAPYError is the login's, which couldn't renew its token.
            except (ClientError, JMAPYError, OSError, TimeoutError) as error:
                _logger.warning(
                    "No WebSocket connection to %s, trying again in %ss: %r",
                    url,
                    delay,
                    error,
                )
            else:
                delay = core.push_retry_delay
                if outcome != "closed":
                    # At once: for new settings, or a server refusing, for none.
                    continue
                _logger.warning(
                    "The WebSocket connection to %s closed, connecting again in %ss",
                    url,
                    delay,
                )
            self._hand_back()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    _ = await self._wake.wait()
            delay = min(delay * 2, core.push_retry_maximum)

    async def _connect(self, url: str, settings: WebSocketSettings) -> _Outcome:
        """
        Connect to `url` and serve the connection until it closes.

        Return "reopened" if it was closed to be made again, and "refused" if the
        server wouldn't speak JMAP over it; raise what a failed handshake raises.
        """
        language = self._language
        headers = {} if language is None else {"Accept-Language": language}
        # The session's client is its HTTP requests': the connection has its own.
        async with (
            self.session.client as client,
            client.ws_connect(
                url,
                protocols=(SUBPROTOCOL,),
                heartbeat=self.heartbeat,
                # The server's maxSizeRequest is its limit; responses have none.
                max_msg_size=0,
                headers=headers,
            ) as socket,
        ):
            if socket.protocol != SUBPROTOCOL:
                _logger.warning(
                    (
                        "%s doesn't speak JMAP over WebSocket (RFC 8887), so requests "
                        "go over HTTP until the session resource changes"
                    ),
                    url,
                )
                self._refused = settings
                return "refused"
            self._connected_with = (language, settings)
            self._reopening = False
            await self._serve(socket, url, settings)
        return "reopened" if self._reopening else "closed"

    async def _serve(
        self, socket: _Socket, url: str, settings: WebSocketSettings
    ) -> None:
        """Take over pushes if the server makes them, and read what it sends."""
        self._socket = socket
        if settings.supports_push:
            self._pushing_on = (socket, url)
            # Pushes sent while there was no connection were lost.
            for repository in self.session.repositories():
                repository.mark_stale()
            if not self._carrying:
                self._carrying = True
                self._handover()
            self._spawn(self._push(socket, url), "jmapy-websocket-push")
        else:
            self._hand_back()
        try:
            async for message in socket:
                if message.type is WSMsgType.TEXT:
                    self._receive(cast("str", message.data), url)
                # Others are binary, which RFC 8887 has clients ignore.
        finally:
            self._socket = self._pushing_on = None
            for request_id, answer in self._waiting.items():
                msg = (
                    f"The WebSocket connection to {url} closed before the server "
                    f"answered request {request_id}, which it may have carried out "
                    "or not"
                )
                with contextlib.suppress(asyncio.InvalidStateError):
                    answer.set_result(JMAPYConnectionError(msg))

    async def _push(self, socket: _Socket, url: str) -> None:
        """Have the server push over `socket` the changes of the types wanted now."""
        async with self._push_lock:
            # None once pushes were handed back: then it is asked to stop.
            pushing = self._pushing_on == (socket, url)
            types: set[str] = self._wanted() if pushing else set()
            # If it closed meanwhile, the reader hands pushes back.
            with contextlib.suppress(ClientError, ConnectionError):
                if self._enabled_on is socket:
                    await socket.send_json({"@type": "WebSocketPushDisable"})
                    self._enabled_on = None
                if types:
                    enable: dict[str, object] = {
                        "@type": "WebSocketPushEnable",
                        "dataTypes": None if "*" in types else sorted(types),
                    }
                    # The server then pushes what changed since (RFC 8887, 4.3.5.2).
                    if (push_state := self._push_states.get(url)) is not None:
                        enable["pushState"] = push_state
                    await socket.send_json(enable)
                    self._enabled_on = socket

    def _receive(self, text: str, url: str) -> None:
        """Act on `text`, a message from the server at `url`."""
        try:
            message = _OBJECT.validate_json(text)
        except ValidationError:
            _logger.warning(
                "%s sent a WebSocket message that isn't JSON: %.200s", url, text
            )
            return
        kind: object = message.get("@type")
        match kind:
            case "Response":
                if not self._answer(message, self._response(message, url)):
                    _logger.warning(
                        "%s answered no request of this session: %.200s", url, text
                    )
            case "RequestError":
                if not self._answer(message, self._refusal(message, url)):
                    self._unclaimed_refusal(url, text)
            case "StateChange":
                self._changed(message, url, text)
            case _:
                # Ignored, as RFC 8887 has clients do with what they don't know.
                pass

    @staticmethod
    def _response(message: dict[str, Any], url: str) -> _Answer:
        """Return the JMAP response `message`, or the error that it isn't one."""
        try:
            return JMAPResponse.model_validate(message)
        except ValidationError as error:
            answer = JMAPYResponseError(f"{url} did not answer with a JMAP response")
            answer.__cause__ = error
            return answer

    @staticmethod
    def _refusal(message: dict[str, Any], url: str) -> _Answer:
        """Return the error that the RequestError `message` stands for."""
        try:
            problem = ProblemDetails.model_validate(message)
        except ValidationError:
            problem = ProblemDetails()
        # A request error is the request's fault, in the 4xx (RFC 8620, 3.6.1).
        return problem.error(url, problem.status or _BAD_REQUEST)

    def _answer(self, message: dict[str, Any], answer: _Answer) -> bool:
        """
        Give the request that `message` answers `answer`.

        False if it names no request of the session's that waits for an answer.
        """
        request = self._waiting.pop(str(message.get("requestId")), None)
        if request is None:
            return False
        with contextlib.suppress(asyncio.InvalidStateError):
            request.set_result(answer)
        return True

    def _unclaimed_refusal(self, url: str, text: str) -> None:
        """
        Act on `text`, a RequestError that names no request of the session's.

        It may be a refusal to push, which names none: Stalwart refuses so a
        WebSocketPushEnable naming a type it can't push. So the event source pushes
        instead, until the connection is made again.
        """
        _logger.warning(
            "%s refused a message without naming the request: %.200s", url, text
        )
        if (pushing_on := self._pushing_on) is not None:
            _logger.warning(
                "The event source pushes in place of %s, until it connects again", url
            )
            self._pushing_on = None
            self._hand_back()
            # Asked to stop, in case it does push.
            self._spawn(self._push(*pushing_on), "jmapy-websocket-push")

    def _changed(self, message: dict[str, Any], url: str, text: str) -> None:
        """Pass on the StateChange `message`, keeping its pushState."""
        try:
            change = StateChange.model_validate(message)
        except ValidationError:
            _logger.warning(
                "%s pushed a StateChange that can't be read: %.200s", url, text
            )
            return
        if isinstance(push_state := message.get("pushState"), str):
            self._push_states[url] = push_state
        self._changes.put_nowait(change)

    async def _deliver(self) -> None:
        """Give each StateChange to `heard`, in order, apart from the reader."""
        while True:
            await self._heard(await self._changes.get())
