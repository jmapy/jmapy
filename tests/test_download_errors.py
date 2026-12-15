# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast

import pytest
from aiohttp import ClientResponseError, ClientSession, web

from jmapy.capability.core import CoreCapability

if TYPE_CHECKING:
    from jmapy.session import JMAPSession


class _Session:
    def __init__(self, base: str) -> None:
        self.download_url: str = (
            base + "/download/{accountId}/{blobId}/{name}?accept={type}"
        )

    @asynccontextmanager
    async def http_client(self) -> AsyncGenerator[ClientSession]:
        async with ClientSession() as client:
            yield client


async def _download(request: web.Request) -> web.Response:
    if request.match_info["blob"] == "gone":
        return web.Response(status=404, text="<html>not found</html>")
    return web.Response(body=b"From: a@b.c\r\n\r\nhi\r\n")


def test_a_failed_download_raises_instead_of_returning_the_error_page() -> None:
    async def scenario() -> None:
        app = web.Application()
        _ = app.router.add_get("/download/{account}/{blob}/{name}", _download)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        server = cast("asyncio.Server", site._server)  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
        port = cast("int", server.sockets[0].getsockname()[1])
        session = cast(
            "JMAPSession", cast("object", _Session(f"http://127.0.0.1:{port}"))
        )
        core = CoreCapability(session)
        try:
            found = [block async for block in core.download_blob("b1", "a")]
            with pytest.raises(ClientResponseError) as error:
                _ = [block async for block in core.download_blob("gone", "a")]
        finally:
            await runner.cleanup()

        assert b"".join(found) == b"From: a@b.c\r\n\r\nhi\r\n"
        assert error.value.status == 404

    asyncio.run(scenario())
