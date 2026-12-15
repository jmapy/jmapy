# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
How a session's requests, uploads and downloads reach the server.

Requests go over the session's WebSocket while it is open, and over HTTP while it
isn't; blobs always go over HTTP. No more requests, nor uploads, are under way at
once than the server allows (RFC 8620, section 2: maxConcurrentRequests and
maxConcurrentUpload): the others wait their turn.
"""

import asyncio
import contextlib
import json
import re
from collections import deque
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote

from aiohttp import ClientResponse
from pydantic import ValidationError

from jmapy.capability.core.models import (
    CoreSessionSettings,
    ProblemDetails,
    UploadResponse,
)
from jmapy.errors import JMAPYLimitError, JMAPYResponseError
from jmapy.models import JMAPResponse

if TYPE_CHECKING:
    from jmapy.capability.core.websocket import WebSocketConnection
    from jmapy.session import JMAPSession

TEN_MB = 10000000
OCTET_STREAM = "application/octet-stream"

_TEMPLATE_VARIABLE = re.compile(r"\{(\w+)\}")


class AsyncReadable(Protocol):
    async def read(self, size: int = -1, /) -> bytes: ...


def expand(template: str, safe: str = "", **values: object) -> str:
    """
    Expand the URI template `template` with `values`, as RFC 6570, level 1 does.

    Each value is percent-encoded whole but for the characters `safe`, and one not
    given is left empty. The session resource's URLs are such templates (RFC 8620,
    section 2): a blob's name may have spaces or slashes, which must not reach the
    URL as they are.
    """

    def value_of(variable: re.Match[str]) -> str:
        value = values.get(variable[1])
        return "" if value is None else quote(str(value), safe=safe)

    return _TEMPLATE_VARIABLE.sub(value_of, template)


async def raise_for_status(resp: ClientResponse) -> None:
    """Raise what a failed HTTP response stands for, with the server's problem."""
    if resp.ok:
        return
    try:
        problem = ProblemDetails.model_validate_json(await resp.read())
    except ValidationError:
        problem = ProblemDetails()
    raise problem.error(str(resp.url), resp.status)


class Limiter:
    """
    Gives turns to as many at once as a limit allows, in the order they came.

    The limit is read each time a turn may be given, so it may change while some
    wait: admit then gives the turns there is now room for.
    """

    def __init__(self, limit: Callable[[], int]) -> None:
        self._limit: Callable[[], int] = limit
        self._taken: int = 0
        self._waiting: deque[asyncio.Future[None]] = deque()
        self._idle: list[asyncio.Future[None]] = []

    @property
    def busy(self) -> bool:
        """Whether a turn is taken, or waited for."""
        # None waits while none is taken: admit gives the first its turn at once.
        return self._taken > 0

    def admit(self) -> None:
        """Give their turns to those waiting that there is room for now."""
        # One at least, or all would wait for ever on a server that allows none.
        while self._waiting and self._taken < max(self._limit(), 1):
            self._taken += 1
            self._waiting.popleft().set_result(None)
        if not self._taken:
            while self._idle:
                # But for one that gave up waiting.
                with contextlib.suppress(asyncio.InvalidStateError):
                    self._idle.pop().set_result(None)

    @asynccontextmanager
    async def turn(self) -> AsyncGenerator[None]:
        """Wait for a turn, and hold it while the block lasts."""
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiting.append(waiter)
        try:
            self.admit()
            await waiter
            yield
        finally:
            if waiter.done() and not waiter.cancelled():
                self._taken -= 1
            else:
                # Cancelled while it waited, before it was given a turn.
                self._waiting.remove(waiter)
            self.admit()

    async def idle(self) -> None:
        """Wait until no turn is taken, nor waited for."""
        while self.busy:
            waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._idle.append(waiter)
            await waiter


class Transport:
    """
    Sends a session's requests and blobs to the server, and waits for its answers.

    Each is sent by the task that asks, so cancelling that task, as a timeout
    around it does, gives up on the request too.
    """

    def __init__(
        self,
        session: "JMAPSession",
        websocket: "WebSocketConnection",
        limits: Callable[[], CoreSessionSettings],
    ) -> None:
        """
        Make the transport of `session`, whose requests go over `websocket` if open.

        `limits` gives the server's limits, as its session resource has them now.
        """
        self.session: JMAPSession = session
        self.websocket: WebSocketConnection = websocket
        self._limits: Callable[[], CoreSessionSettings] = limits
        self._requests: Limiter = Limiter(lambda: limits().max_concurrent_requests)
        self._uploads: Limiter = Limiter(lambda: limits().max_concurrent_upload)

    def limits_changed(self) -> None:
        """Follow the server's new limits: more may be under way at once now."""
        self._requests.admit()
        self._uploads.admit()

    async def idle(self) -> None:
        """Wait until no request or upload is under way, nor waits its turn."""
        while self._requests.busy or self._uploads.busy:
            await self._requests.idle()
            await self._uploads.idle()

    async def request(self, body: Mapping[str, object]) -> JMAPResponse:
        """
        Send `body`, an API request, and return the server's response.

        Over the WebSocket if it is open, and else over HTTP. JMAPYLimitError,
        sending nothing, if it is larger than the server's maxSizeRequest;
        JMAPYRequestError if the server refuses it, and JMAPYResponseError if what
        it answers isn't a JMAP response.
        """
        data = json.dumps(body).encode()
        JMAPYLimitError.check(
            "maxSizeRequest",
            self._limits().max_size_request,
            len(data),
            "The size of the request in bytes",
        )
        async with self._requests.turn():
            answer = await self.websocket.request(body)
            return await self._post(data) if answer is None else answer

    async def _post(self, data: bytes) -> JMAPResponse:
        session = self.session
        headers = {"Content-Type": "application/json"}
        if session.accept_language is not None:
            headers["Accept-Language"] = session.accept_language
        # `async with` on the response too: it hands the connection back to a
        # shared client's pool even when reading the body fails.
        async with (
            session.http_client() as client,
            client.post(session.api_url, headers=headers, data=data) as resp,
        ):
            await raise_for_status(resp)
            content = await resp.content.read()
        try:
            return JMAPResponse.model_validate_json(content)
        except ValidationError as exc:
            msg = f"{session.api_url} did not answer with a JMAP response"
            raise JMAPYResponseError(msg) from exc

    async def upload(
        self,
        stream: bytes | AsyncReadable,
        account_id: str,
        content_type: str = OCTET_STREAM,
    ) -> UploadResponse:
        """
        Upload `stream` to `account_id` as a blob of `content_type`.

        JMAPYLimitError if it is bytes, more than the server's maxSizeUpload: one
        read from a stream is left to the server to refuse.
        """
        if isinstance(stream, bytes):
            JMAPYLimitError.check(
                "maxSizeUpload",
                self._limits().max_size_upload,
                len(stream),
                "The size of the upload in bytes",
            )
        url = expand(self.session.upload_url, accountId=account_id)
        async with (
            self._uploads.turn(),
            self.session.http_client() as client,
            client.post(
                url, data=stream, headers={"Content-Type": content_type}
            ) as resp,
        ):
            await raise_for_status(resp)
            content = await resp.content.read()
        try:
            return UploadResponse.model_validate_json(content)
        except ValidationError as exc:
            msg = f"The upload to {url} did not answer with an upload response"
            raise JMAPYResponseError(msg) from exc

    async def download(
        self,
        blob_id: str,
        account_id: str,
        chunk_size: int = TEN_MB,
        *,
        name: str | None = None,
        content_type: str | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Download the blob `blob_id` of `account_id`, in blocks of `chunk_size` bytes.

        The server sends it as `content_type`, and names it `name` for a browser to
        save it as (RFC 8620, section 6.2); they are application/octet-stream and
        the blob id unless given.
        """
        url = expand(
            self.session.download_url,
            accountId=account_id,
            blobId=blob_id,
            type=OCTET_STREAM if content_type is None else content_type,
            name=blob_id if name is None else name,
        )
        async with self.session.http_client() as client, client.get(url) as resp:
            # An error page is not the blob: a 404 or a 503 must reach the caller as
            # an error, not as the blob's bytes.
            resp.raise_for_status()
            while block := await resp.content.read(chunk_size):
                yield block
