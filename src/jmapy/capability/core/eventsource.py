# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
The event source (RFC 8620, section 7.3): pushes, over a long HTTP response.

While a session runs with enable_sse, its EventSourceConnection holds a connection
to the server's event source for the types whose changes are wanted, making it
again whenever it fails, or those types change. It holds none while there is
nothing to listen for, as while the WebSocket carries the pushes instead.
"""

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import TYPE_CHECKING

from aiohttp import ClientError, ClientTimeout
from aiosse import EventSource, MessageEvent
from aiosse.source import DisconnectionError
from pydantic import BaseModel, ValidationError

from jmapy.capability.core.push import StateChange
from jmapy.capability.core.transport import expand
from jmapy.errors import JMAPYError

if TYPE_CHECKING:
    from jmapy.session import JMAPSession

_logger = logging.getLogger(__name__)

_SLOWEST_FIRST_PING = 30
"""
The longest a server may take to ping when asked to ping sooner: it may not make
its least interval longer than this (RFC 8620, section 7.3).
"""

_STREAM_TIMEOUT = ClientTimeout(total=None, sock_connect=30)
"""
The event source's: no total, which would cut the stream off (aiohttp's default
ends it after five minutes). The pings tell when it is dead instead.
"""

_QUICK_CLOSE = 1.0
"""
Seconds within which a connection closed after a state change counts as closed at
once: one that is, again and again, isn't made again at once but after the usual
wait, should the server push a state change as each connection starts.
"""


class _Ping(BaseModel):
    """What an event source's ping says: the seconds it waits between pings."""

    interval: float


def _silence(interval: float) -> float | None:
    """Return how long a connection pinging every `interval` s may be silent."""
    return 2 * interval if interval > 0 else None


def _silence_after(ping: MessageEvent, silence: float | None) -> float | None:
    """Return how long the connection may be silent, as `ping` says."""
    try:
        return _silence(_Ping.model_validate_json(ping.data).interval)
    except ValidationError:
        return silence


async def _next(
    events: AsyncIterator[MessageEvent],
    interrupted: asyncio.Future[None],
    silence: float | None,
) -> MessageEvent | None:
    """
    Return the next of `events`, or None if `interrupted` comes first.

    An event that comes with the interruption is returned, not lost: the call
    after it returns None. TimeoutError if neither comes in `silence` seconds.
    """
    if interrupted.done():
        return None
    reading = asyncio.ensure_future(anext(events))
    try:
        done, _ = await asyncio.wait(
            (reading, interrupted),
            timeout=silence,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        # Given up on, unless it came: awaited with wait, which doesn't raise it.
        if reading.cancel():
            _ = await asyncio.wait((reading,))
    if reading in done:
        return reading.result()
    if not done:
        msg = f"It sent nothing for {silence}s, not even a ping"
        raise TimeoutError(msg)
    return None


class EventSourceConnection:
    """
    The session's connection to the server's event source, kept while it runs.

    A connection that can't be made, that drops, or that goes silent for longer
    than its pings allow is made again, after a wait that doubles with each
    failure in a row (push_retry_delay, push_retry_maximum). Pushes sent with
    none are lost, so every repository catches up on its next read once there is
    one again. One closed after a state change, as push_close_after_state asks,
    is made again at once.
    """

    def __init__(
        self,
        session: "JMAPSession",
        *,
        heard: Callable[[StateChange], Awaitable[None]],
    ) -> None:
        """
        Make the connection of `session`, which start opens.

        Each StateChange the server pushes is given to `heard`, in order.
        """
        self.session: JMAPSession = session
        self._heard: Callable[[StateChange], Awaitable[None]] = heard
        self._types: frozenset[str] = frozenset()
        self._connected: bool = False
        self._interrupt: asyncio.Future[None] | None = None
        """Done when the connection is to be made again, or dropped."""
        self._task: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        """Whether the connection is open: the server pushes over it while it is."""
        return self._connected

    def start(self) -> None:
        """Hold a connection for the types listened for, from now until stop."""
        self._task = asyncio.create_task(self._run(), name="jmapy-event-source")

    async def stop(self) -> None:
        """Close the connection, if start opened one."""
        task, self._task = self._task, None
        if task is not None:
            _ = task.cancel()
            _ = await asyncio.gather(task, return_exceptions=True)

    def listen_for(self, types: Iterable[str]) -> None:
        """
        Have the server push the changes of `types`, or of every type for "*".

        The connection is made again if they aren't those it was made for. With
        none, it is dropped, and none held until there are some.
        """
        types = frozenset(types)
        if types != self._types:
            self._types = types
            self.reconnect()

    def reconnect(self) -> None:
        """Make the connection again, as for another event source URL."""
        if self._interrupt is not None and not self._interrupt.done():
            self._interrupt.set_result(None)

    async def _run(self) -> None:
        """Hold a connection for the types listened for, whatever they become."""
        while True:
            self._interrupt = asyncio.get_running_loop().create_future()
            if self._types:
                await self._listen(self._types, self._interrupt)
            else:
                await self._interrupt

    async def _listen(
        self, types: frozenset[str], interrupted: asyncio.Future[None]
    ) -> None:
        """Hold a connection for `types`, made again as it fails, until interrupted."""
        core = self.session.core
        url = expand(
            self.session.sse_url,
            # The types are a list, of names or "*", that the server splits.
            safe=",*",
            types=",".join(sorted(types)),
            closeafter="state" if core.push_close_after_state else "no",
            ping=core.push_ping,
        )
        delay = core.push_retry_delay
        loop = asyncio.get_running_loop()
        while True:
            after_state = False
            connected_at = math.inf
            silence = _silence(
                core.push_ping and max(core.push_ping, _SLOWEST_FIRST_PING)
            )
            try:
                # jmapy connects again itself, to know when it does.
                async with EventSource(
                    url,
                    retry_maximum=0,
                    middlewares=[self.session.auth.middleware],
                    raise_for_status=True,
                    timeout=_STREAM_TIMEOUT,
                ) as source:
                    connected_at = loop.time()
                    self._connected = True
                    for repository in self.session.repositories():
                        repository.mark_stale()
                    events = aiter(source)
                    while (
                        event := await _next(events, interrupted, silence)
                    ) is not None:
                        after_state = event.event == "state"
                        if event.event == "ping":
                            silence = _silence_after(event, silence)
                        await self._pushed(event, url)
                        delay = core.push_retry_delay
                    return
            except DisconnectionError as error:
                if not (after_state and core.push_close_after_state):
                    _no_connection(url, delay, error)
                elif loop.time() - connected_at >= _QUICK_CLOSE:
                    # Closed after the change, as asked: connect again at once.
                    continue
            # A JMAPYError is the login's, which couldn't renew its token.
            except (ClientError, JMAPYError, StopAsyncIteration, TimeoutError) as error:
                _no_connection(url, delay, error)
            finally:
                self._connected = False
            _ = await asyncio.wait((interrupted,), timeout=delay)
            if interrupted.done():
                return
            delay = min(delay * 2, core.push_retry_maximum)

    async def _pushed(self, event: MessageEvent, url: str) -> None:
        """Give the state change that `event` is to those who hear them."""
        # The others are pings, which only keep the connection open.
        if event.event != "state":
            return
        try:
            change = StateChange.model_validate_json(event.data)
        except ValidationError:
            _logger.warning(
                "%s pushed a state change that can't be read: %.200s", url, event.data
            )
            return
        await self._heard(change)


def _no_connection(url: str, delay: float, error: Exception) -> None:
    _logger.warning(
        "No push connection to %s, trying again in %ss: %r", url, delay, error
    )
